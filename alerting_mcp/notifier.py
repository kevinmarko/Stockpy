"""
InvestYo Quant Platform — Alerting / Notification Dispatcher
=============================================================
Lightweight, multi-channel notification system for the cloud-hosted
pipeline. Supports Ntfy.sh (free push), Email (SMTP), and Slack webhooks.

Configuration lives in .env:
    ALERT_NTFY_TOPIC=<random, unguessable topic>
    ALERT_EMAIL_TO=you@example.com
    ALERT_EMAIL_FROM=investyo-alerts@gmail.com
    ALERT_EMAIL_SMTP_HOST=smtp.gmail.com
    ALERT_EMAIL_SMTP_PORT=587
    ALERT_EMAIL_SMTP_PASSWORD=<app-password>
    ALERT_SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...
    ALERT_CHANNELS=ntfy,email   # comma-separated active channels
"""

import os
from settings import settings
from alerting import ntfy_header_value
import json
import logging
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from typing import List, Optional
from urllib.request import Request, urlopen
from urllib.error import URLError

logger = logging.getLogger(__name__)

# ── Channel Implementations ──────────────────────────────────────────────────

def _send_ntfy(title: str, message: str, priority: str = "default") -> bool:
    """Send a push notification via ntfy.sh (free, no account required)."""
    # No default topic: anyone can read a topic whose name they can guess.
    topic = (settings.ALERT_NTFY_TOPIC or "").strip()
    if not topic:
        logger.warning("ALERT_NTFY_TOPIC not set; skipping ntfy")
        return False
    url = f"https://ntfy.sh/{topic}"

    priority_map = {"low": "2", "default": "3", "high": "4", "urgent": "5"}
    ntfy_priority = priority_map.get(priority, "3")

    try:
        req = Request(url, data=message.encode("utf-8"), method="POST")
        req.add_header("Title", ntfy_header_value(title))
        req.add_header("Priority", ntfy_priority)
        req.add_header("Tags", "chart_with_upwards_trend")
        # Bandit B310: `url` has a hardcoded "https://ntfy.sh/" scheme+host;
        # only the path segment (from ALERT_NTFY_TOPIC) is operator-set.
        with urlopen(req, timeout=10) as resp:  # nosec B310
            if resp.status == 200:
                logger.info("Ntfy notification sent: %s", title)
                return True
            logger.warning("Ntfy returned status %d", resp.status)
            return False
    except (URLError, OSError) as exc:
        logger.error("Ntfy send failed: %s", exc)
        return False
    except Exception as exc:
        # Never let a failed push escape to the caller (a bad header value used
        # to raise UnicodeEncodeError here, which is neither URLError nor OSError).
        logger.error("Ntfy send failed (unexpected): %s", exc)
        return False


def _send_email(title: str, message: str, priority: str = "default") -> bool:
    """Send an email notification via SMTP."""
    smtp_host = settings.ALERT_EMAIL_SMTP_HOST or "smtp.gmail.com"
    smtp_port = int(settings.ALERT_EMAIL_SMTP_PORT or 587)
    smtp_password = settings.ALERT_EMAIL_SMTP_PASSWORD
    email_from = settings.ALERT_EMAIL_FROM or "investyo-alerts@gmail.com"
    email_to = settings.ALERT_EMAIL_TO

    if not smtp_password:
        logger.warning("ALERT_EMAIL_SMTP_PASSWORD not set; skipping email")
        return False
    if not (email_to or "").strip():
        logger.warning("ALERT_EMAIL_TO not set; skipping email")
        return False

    try:
        msg = MIMEMultipart()
        msg["From"] = email_from
        msg["To"] = email_to
        msg["Subject"] = f"[InvestYo] {title}"
        if priority in ("high", "urgent"):
            msg["X-Priority"] = "1"

        msg.attach(MIMEText(message, "plain"))

        with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
            server.starttls()
            server.login(email_from, smtp_password)
            server.send_message(msg)

        logger.info("Email notification sent: %s", title)
        return True
    except Exception as exc:
        logger.error("Email send failed: %s", exc)
        return False


def _send_slack(title: str, message: str, priority: str = "default") -> bool:
    """Send a Slack notification via incoming webhook."""
    webhook_url = settings.ALERT_SLACK_WEBHOOK_URL
    if not webhook_url:
        logger.warning("ALERT_SLACK_WEBHOOK_URL not set; skipping Slack")
        return False

    emoji = {"low": "ℹ️", "default": "📊", "high": "⚠️", "urgent": "🚨"}.get(priority, "📊")
    payload = json.dumps({
        "text": f"{emoji} *{title}*\n{message}",
    }).encode("utf-8")

    try:
        req = Request(webhook_url, data=payload, method="POST")
        req.add_header("Content-Type", "application/json")
        # Bandit B310: `webhook_url` is ALERT_SLACK_WEBHOOK_URL, an
        # operator-set env var (see above), never raw external input.
        with urlopen(req, timeout=10) as resp:  # nosec B310
            if resp.status == 200:
                logger.info("Slack notification sent: %s", title)
                return True
            logger.warning("Slack returned status %d", resp.status)
            return False
    except (URLError, OSError) as exc:
        logger.error("Slack send failed: %s", exc)
        return False


# ── Dispatcher ────────────────────────────────────────────────────────────────

CHANNEL_HANDLERS = {
    "ntfy": _send_ntfy,
    "email": _send_email,
    "slack": _send_slack,
}


def get_active_channels() -> List[str]:
    """Returns the list of active alert channels from .env."""
    raw = settings.ALERT_CHANNELS or "ntfy"
    return [ch.strip().lower() for ch in raw.split(",") if ch.strip()]


def send(
    title: str,
    message: str,
    *,
    priority: str = "default",
    channels: Optional[List[str]] = None,
) -> dict:
    """
    Dispatch a notification to all active channels.

    Args:
        title: Short notification title (e.g. "Daily Pipeline Complete").
        message: Full notification body.
        priority: One of 'low', 'default', 'high', 'urgent'.
        channels: Override active channels. If None, the channels chosen with
            the ``configure_alerts`` tool (alert_config.json), else .env's.

    Returns:
        Dict mapping channel name → bool (success/failure).
    """
    active = channels or get_alert_config()["channels"]
    results = {}

    for channel in active:
        handler = CHANNEL_HANDLERS.get(channel)
        if handler is None:
            logger.warning("Unknown alert channel: %s", channel)
            results[channel] = False
            continue
        try:
            results[channel] = handler(title, message, priority)
        except Exception as exc:
            logger.error("Channel %s raised: %s", channel, exc)
            results[channel] = False

    return results


# ── Alert Configuration Store ─────────────────────────────────────────────────

_ALERT_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "alert_config.json"
)


# The events configure_alerts can switch. Each real sender asks event_enabled().
DEFAULT_ALERT_EVENTS = {
    "signal_fired": True,
    "model_stale": True,
    "pipeline_failed": True,
    "pit_audit_failed": True,
}


def get_alert_config() -> dict:
    """The current alert configuration: alert_config.json over the defaults
    (.env's channels, every event on). A missing or corrupt file, or a missing
    or malformed key in it, means the default."""
    saved: dict = {}
    if os.path.exists(_ALERT_CONFIG_PATH):
        try:
            with open(_ALERT_CONFIG_PATH, "r") as f:
                loaded = json.load(f)
            saved = loaded if isinstance(loaded, dict) else {}
        except Exception as exc:
            logger.warning("alert_config.json is unreadable (%s); using the defaults", exc)
    channels = saved.get("channels")
    events = saved.get("events")
    return {
        "channels": channels if isinstance(channels, list) else get_active_channels(),
        "events": {**DEFAULT_ALERT_EVENTS, **(events if isinstance(events, dict) else {})},
    }


def save_alert_config(config: dict) -> None:
    """Persist the alert configuration to disk. Channels that are simply
    .env's are left out, so a later ALERT_CHANNELS edit still takes effect."""
    config = dict(config)
    if config.get("channels") == get_active_channels():
        config.pop("channels", None)
    with open(_ALERT_CONFIG_PATH, "w") as f:
        json.dump(config, f, indent=2)


def event_enabled(event: str) -> bool:
    """False only when ``configure_alerts`` switched ``event`` off. Never raises."""
    try:
        return get_alert_config()["events"].get(event, True) is not False
    except Exception as exc:  # noqa: BLE001 - a broken config must not mute an alert
        logger.warning("alert event %s: config unreadable (%s); treated as on", event, exc)
        return True
