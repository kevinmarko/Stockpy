"""sw226 (2026-11): Gravity's step-29 alerting audit must never send a real
ntfy push.

``alerting.notify()`` reads ``settings.ALERT_NTFY_TOPIC``; the audit used to
pop the unused ``os.environ['NTFY_TOPIC']`` instead, so with a topic
configured every Gravity run pushed two test alerts to the operator's phone.
The audit now patches the settings field to None (and stubs ``urlopen``)
around its notify() calls. ``Gravity AI Review Suite.py`` has spaces in its
filename, so it is loaded by path.
"""

from __future__ import annotations

import importlib.util
import urllib.request
from pathlib import Path

import pytest

from settings import settings

_GRAVITY = Path(__file__).resolve().parent.parent / "Gravity AI Review Suite.py"


@pytest.fixture(scope="module")
def gravity_module():
    spec = importlib.util.spec_from_file_location("gravity_ai_review_suite_sw226", _GRAVITY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_alerting_audit_sends_no_push_even_with_a_topic_configured(gravity_module, monkeypatch):
    pushes = []

    def _record(*a, **k):
        pushes.append(a)
        raise OSError("test: no network")

    monkeypatch.setattr(settings, "ALERT_NTFY_TOPIC", "operator-real-topic")
    monkeypatch.setattr(urllib.request, "urlopen", _record)

    auditor = gravity_module.GravityAIAuditor()
    auditor.run_alerting_module_audit()
    audit = auditor.report["step_29_alerting_module_audit"]

    assert pushes == [], "the audit sent a real ntfy push"
    assert audit["notify_attempted_network_push"] is False
    assert audit["notify_noop_when_unset"] is True
    assert audit["ntfy_topic_not_in_headers_source"] is True
    assert audit["status"] == "PASSED", audit
    # The operator's topic is restored afterwards.
    assert settings.ALERT_NTFY_TOPIC == "operator-real-topic"
