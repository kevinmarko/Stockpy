"""
alerting.py — Structured logging setup and push-notification dispatcher
=======================================================================
Responsibilities
----------------
1. setup_logging()   — configure root logging ONCE: a structured
                        timestamp/level/module/message formatter, a
                        RotatingFileHandler writing to logs/investyo.log
                        (10 MB × 5 backups, UTF-8), and a StreamHandler
                        to stderr.  Safe to call multiple times — the
                        function is idempotent via a root-handler guard.

2. notify()          — POST a push notification to ntfy.sh using the
                        ALERT_NTFY_TOPIC Settings field.  Returns immediately
                        (no-op) when ALERT_NTFY_TOPIC is unset.  Network
                        failures are caught and logged as WARNING — the app
                        never crashes on a failed push.  Secrets MUST NOT be
                        passed in title or message.

3. summarize_run()   — return a short human-readable text summary of a
                        RunResult, suitable for both logging and ntfy
                        notification bodies.  Designed to avoid a
                        circular import: accepts any duck-typed object
                        with recommendations / errors / started_at /
                        duration_seconds attributes (matching RunResult).

Usage (pattern from the archived main.py)
-----------------------------------------
    from alerting import notify, setup_logging, summarize_run

    def main() -> None:
        setup_logging()          # ← very first call (the daemon does this)
        ...
        result = run_once(...)
        summary = summarize_run(result)   # daemon: pipeline/agentic_queue.py
        logger.info("\\n%s", summary)
        if result.errors:
            notify("InvestYo ⚠ Errors", ..., priority="high")
        elif first_clean_run:
            notify("InvestYo ✓ Complete", summary, priority="default")

Two-system note (observability/alerts.py)
------------------------------------------
This module is narrowly scoped to the daemon's advisory-cycle mobile push
notification (ntfy.sh) and root-logger setup for the daemon entry point. It is
a **separate, parallel** system from ``observability/alerts.py`` — the
general multi-channel (console/file/Discord/Slack/email) alert dispatcher
used by strategy/risk/execution-layer code, ``prompt_registry``, and
``validation/drift``. The two modules are deliberately **not merged**: a
personal phone push (this module's ``notify()``) and a team/ops-channel
dispatcher (``observability/alerts.py``) serve genuinely different audiences
and have no shared code path. If you are adding a new alert trigger outside
the daemon's advisory/queue steps, use ``observability.alerts.send_alert()``
instead of this module. See ``observability/alerts.py``'s module docstring
for its own side of this cross-reference.
"""

from __future__ import annotations

import base64
import logging
import logging.handlers
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from settings import settings
from shared.advice_label import is_watch_only

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration constants
# ---------------------------------------------------------------------------
_LOGS_DIR = settings.LOCAL_DATA_ROOT / "logs"
_LOG_FILE = _LOGS_DIR / "investyo.log"
_LOG_MAX_BYTES = 10 * 1024 * 1024   # 10 MB per rotating segment
_LOG_BACKUP_COUNT = 5               # keep 5 rotated files → 50 MB max on disk
_NTFY_BASE_URL = "https://ntfy.sh"
_NTFY_REQUEST_TIMEOUT_S = 10

# Valid ntfy priority strings (https://docs.ntfy.sh/publish/#message-priority)
_VALID_PRIORITIES = frozenset({"max", "urgent", "high", "default", "low", "min"})


# ---------------------------------------------------------------------------
# setup_logging
# ---------------------------------------------------------------------------

def setup_logging(log_level: str = "INFO") -> None:
    """Configure the root logger with a rotating file handler and a console handler.

    Idempotent: if handlers are already attached to the root logger this
    function returns immediately so it is safe to call in tests, at import
    time, or from multiple entry points.

    The LOG_LEVEL environment variable overrides the ``log_level`` argument.

    Handler layout
    --------------
    RotatingFileHandler : logs/investyo.log, UTF-8, 10 MB, 5 backups.
                          The ``logs/`` directory is created automatically.
    StreamHandler       : stderr, same level and formatter as the file.

    Formatter
    ---------
    ``"YYYY-MM-DD HH:MM:SS  LEVEL     module.submodule — message"``

    Parameters
    ----------
    log_level :
        Default minimum level string (``"DEBUG"``/``"INFO"``/``"WARNING"``…).
        Overridden by the ``LOG_LEVEL`` env var when set.
    """
    root = logging.getLogger()
    if root.handlers:
        # Already configured — adding handlers again would duplicate log lines.
        return

    effective_str = (settings.LOG_LEVEL or log_level).upper()
    numeric_level = getattr(logging, effective_str, logging.INFO)
    root.setLevel(numeric_level)

    formatter = logging.Formatter(
        fmt="%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # ── Rotating file handler ─────────────────────────────────────────────────
    try:
        _LOGS_DIR.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            filename=str(_LOG_FILE),
            maxBytes=_LOG_MAX_BYTES,
            backupCount=_LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.setLevel(numeric_level)
        root.addHandler(file_handler)
    except OSError as exc:
        # Unable to write to disk (permissions, read-only FS, etc.).
        # Fall through to console-only — never crash the app over logging.
        print(f"[alerting] WARNING: could not create rotating log handler: {exc}")

    # ── Console (stderr) handler ──────────────────────────────────────────────
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.setLevel(numeric_level)
    root.addHandler(console_handler)

    root.info(
        "Logging initialised — level=%s  file=%s",
        effective_str,
        _LOG_FILE,
    )


def ntfy_header_value(text: str) -> str:
    """Make *text* safe to send as an ntfy HTTP header value (e.g. ``Title``).

    ``http.client`` encodes every header value as Latin-1, so a title holding an
    emoji or a character such as an em dash raised ``UnicodeEncodeError`` before
    the request was sent, and the whole push was lost (2026-11-18: 56 dropped
    alerts since 2026-11-16). Plain ASCII passes through unchanged. Anything
    else is sent as an RFC 2047 encoded word (``=?UTF-8?B?<base64>?=``), which
    ntfy decodes back to the original text (https://docs.ntfy.sh/publish/,
    "Message title"). CR/LF become spaces: a header cannot span lines, and
    ``http.client`` rejects one that tries.
    """
    flat = " ".join(str(text).splitlines()).strip()
    if flat.isascii():
        return flat
    encoded = base64.b64encode(flat.encode("utf-8")).decode("ascii")
    return f"=?UTF-8?B?{encoded}?="


# ---------------------------------------------------------------------------
# notify
# ---------------------------------------------------------------------------

def notify(
    title: str,
    message: str,
    priority: str = "default",
) -> bool:
    """POST a push notification to ntfy.sh via the ALERT_NTFY_TOPIC environment variable.

    Returns True if sent successfully, False otherwise.

    This is **fire-and-forget**: network failures are caught and logged as
    WARNING; they never propagate.  When ``ALERT_NTFY_TOPIC`` is unset the function
    returns immediately (silent no-op) — no crash, no side-effect.

    Security invariant
    ------------------
    Secrets (API keys, passwords, MFA seeds) MUST NOT be passed in ``title``
    or ``message``.  The function adds no ``Authorization`` header; ntfy.sh
    topics are access-controlled by the topic name alone (keep the topic
    unguessable, or run a self-hosted server with token auth and add the
    ``Authorization`` header in your own wrapper).

    ntfy priority levels (low → high alert urgency)
    ------------------------------------------------
    ``"min"``     : no sound, no banner.
    ``"low"``     : no sound.
    ``"default"`` : system default sound.
    ``"high"``    : always makes a sound.
    ``"urgent"``  : bypasses Do-Not-Disturb on iOS and Android.
    ``"max"``     : same as urgent — reserved for true emergencies.

    Parameters
    ----------
    title :
        Short notification heading shown as the push title on mobile.
    message :
        Notification body.  Keep under ~1 000 characters for readability.
    priority :
        ntfy priority string (see table above).  Defaults to ``"default"``.
        Unknown strings are silently replaced with ``"default"``.
    """
    topic = (settings.ALERT_NTFY_TOPIC or "").strip()
    if not topic:
        return False  # ALERT_NTFY_TOPIC not configured → silent no-op

    if priority not in _VALID_PRIORITIES:
        priority = "default"

    url = f"{_NTFY_BASE_URL}/{topic}"
    body = message.encode("utf-8")

    req = urllib.request.Request(
        url=url,
        data=body,
        method="POST",
        headers={
            "Title": ntfy_header_value(title),
            "Priority": priority,
            "Content-Type": "text/plain; charset=utf-8",
        },
    )

    try:
        # Bandit B310: `req` targets ntfy.sh, built from the operator's own
        # ALERT_NTFY_TOPIC env var (see the docstring above), never a raw/attacker-
        # controlled URL or scheme.
        with urllib.request.urlopen(req, timeout=_NTFY_REQUEST_TIMEOUT_S) as resp:  # nosec B310
            if resp.status not in (200, 201):
                # CONSTRAINT #3: ALERT_NTFY_TOPIC is a SECRET_KEYS field (it functions
                # like a bearer token -- ntfy.sh access-controls a topic by its name
                # alone, per this function's own docstring above) and must never be
                # logged in cleartext. Log only that a topic was configured, not what
                # it is.
                logger.warning(
                    "ntfy POST returned unexpected HTTP %d for the configured topic.",
                    resp.status,
                )
                return False
            else:
                logger.debug("ntfy push sent (priority=%s title=%r).", priority, title)
                return True
    except urllib.error.URLError as exc:
        logger.warning("ntfy notification failed (network error): %s", exc)
        return False
    except Exception as exc:
        # Catch-all: never let a failed push crash the analysis pipeline.
        logger.warning("ntfy notification failed (unexpected): %s", exc)
        return False


# ---------------------------------------------------------------------------
# send_model_staleness_alert
# ---------------------------------------------------------------------------

def send_model_staleness_alert(model_key: str, days_old: int) -> None:
    """Warn when a model has crossed the retrain-staleness window.

    The threshold is live-imported from ``shared.help_content.MODEL_RETRAIN_WINDOW_DAYS``
    (never re-typed as a literal here) -- mirrors ``pilots/models.py``'s own
    lazy-import convention for the same constant, so the staleness window
    stays in sync with the live config without a separate update step.

    Dispatches via ``observability.alerts.send_alert`` (the general multi-
    channel alert dispatcher -- see this module's own docstring for why this
    is NOT routed through ``notify()`` above) with a per-model ``dedup_key``
    so a model that stays stale doesn't re-alert every time this is called.

    No-op (never raises) when ``days_old`` is within the retrain window, when
    the ``model_stale`` event is switched off (MCP ``configure_alerts``), or
    when the threshold constant can't be imported (dead-letter — a staleness
    check must never crash the caller).
    """
    try:
        from shared.help_content import MODEL_RETRAIN_WINDOW_DAYS
    except Exception:  # noqa: BLE001 - dead-letter, mirrors pilots/models.py's own guard
        logger.debug("MODEL_RETRAIN_WINDOW_DAYS unavailable; skipping staleness check")
        return

    if days_old <= MODEL_RETRAIN_WINDOW_DAYS:
        return

    from alerting_mcp.notifier import event_enabled

    if not event_enabled("model_stale"):
        logger.info("Model staleness alert for %s not sent: switched off in alert_config.json", model_key)
        return

    from observability.alerts import send_alert

    send_alert(
        level="WARNING",
        message=(
            f"Model '{model_key}' is {days_old} days old "
            f"(exceeds the {MODEL_RETRAIN_WINDOW_DAYS}-day retrain window). "
            "Consider retraining."
        ),
        extra={"model": model_key, "age_days": days_old},
        dedup_key=f"model_stale_{model_key}",
    )


# ---------------------------------------------------------------------------
# summarize_run
# ---------------------------------------------------------------------------

def summarize_run(result: Any) -> str:
    """Produce a short, human-readable summary of a RunResult.

    Accepts any duck-typed object with attributes matching the archived
    ``main.RunResult``: ``recommendations``, ``errors``, ``started_at``,
    ``duration_seconds`` (the daemon passes ``agentic_queue._RunSummary``).

    The returned string is suitable for:
    * An ``INFO`` log line after each pipeline cycle.
    * An ntfy push-notification body (keep under 1 KB).

    Example output
    --------------
    ::

        InvestYo Run — 2026-06-25 09:35:01 UTC  (8.4 s)
        Universe: 12 evaluated  (11 OK, 1 error)
        Signals : BUY=4  HOLD=6  SELL=1
        Errors  : 1  (TSLA @ advisory_evaluate)
        ── Top 3 actionable ──────────────────────────────────
          1. BUY  AAPL     conviction=0.82  pos=4.5%  "Strong momentum with..."
          2. BUY  MSFT     conviction=0.71  pos=3.2%  "Multifactor score high..."
          3. SELL INTC     conviction=0.65  pos=0.0%  "Below cost basis, bearish..."

    Parameters
    ----------
    result :
        A ``RunResult`` (or any object with the same attribute shape).

    Returns
    -------
    str
        Multi-line summary string; never raises.
    """
    recs = getattr(result, "recommendations", [])
    errors = getattr(result, "errors", [])
    started_at = getattr(result, "started_at", None)
    duration = float(getattr(result, "duration_seconds", 0.0))

    n_total = len(recs) + len(errors)
    n_ok = len(recs)
    n_err = len(errors)

    buys  = sum(1 for r in recs if getattr(r, "action", "") == "BUY")
    holds = sum(1 for r in recs if getattr(r, "action", "") == "HOLD")
    sells = sum(1 for r in recs if getattr(r, "action", "") == "SELL")

    ts_str = (
        started_at.strftime("%Y-%m-%d %H:%M:%S UTC")
        if started_at is not None
        else "unknown"
    )

    lines: list[str] = [
        f"InvestYo Run — {ts_str}  ({duration:.1f} s)",
        f"Universe: {n_total} evaluated  ({n_ok} OK, {n_err} error{'s' if n_err != 1 else ''})",
        f"Signals : BUY={buys}  HOLD={holds}  SELL={sells}",
    ]

    # A BUY with no proven edge, or sized at 0%, is something to watch, not to act
    # on (shared/advice_label.py), so it is counted here and left out of the top 3.
    n_watch = sum(1 for r in recs if is_watch_only(getattr(r, "headline", None)))
    if n_watch:
        lines.append(f"Watch   : {n_watch} of the BUYs are watch only (not proven, or sized at 0%)")

    if errors:
        err_preview = ", ".join(
            f"{e.get('symbol', '?')} @ {e.get('stage', '?')}"
            for e in errors[:3]
        )
        suffix = f" … +{n_err - 3} more" if n_err > 3 else ""
        lines.append(f"Errors  : {n_err}  ({err_preview}{suffix})")
    else:
        lines.append("Errors  : 0  (clean run)")

    # ── Top 3 highest-conviction actionable recommendations ───────────────────
    actionable = [
        r for r in recs
        if getattr(r, "action", "HOLD") in ("BUY", "SELL")
        and not is_watch_only(getattr(r, "headline", None))
    ]
    actionable.sort(key=lambda r: getattr(r, "conviction", 0.0), reverse=True)
    top3 = actionable[:3]

    if top3:
        lines.append("── Top 3 actionable ──────────────────────────────────")
        for i, r in enumerate(top3, start=1):
            symbol    = getattr(r, "symbol", "?")
            action    = getattr(r, "action", "?")
            conv      = float(getattr(r, "conviction", 0.0))
            pct       = float(getattr(r, "suggested_position_pct", 0.0)) * 100.0
            rationale = str(getattr(r, "rationale", ""))[:60]
            lines.append(
                f"  {i}. {action:<4} {symbol:<8} "
                f"conviction={conv:.2f}  pos={pct:.1f}%  \"{rationale}\""
            )

    return "\n".join(lines)
