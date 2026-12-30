"""alert_config.json, written by the MCP ``configure_alerts`` tool, takes effect.

The tool answered "Alert Configuration Updated" while nothing read the file:
sending used .env's ALERT_CHANNELS and every event kept alerting. These tests go
through the real tool and then the real senders, with only the transport faked.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import alerting
import investyo_mcp_server as srv
import watch_engine as we
from alerting_mcp import notifier
from pipeline import agentic_queue
from settings import settings


@pytest.fixture(autouse=True)
def config_path(monkeypatch, tmp_path):
    path = tmp_path / "alert_config.json"
    monkeypatch.setattr(notifier, "_ALERT_CONFIG_PATH", str(path))
    monkeypatch.setattr(settings, "ALERT_CHANNELS", "ntfy,slack")
    return path


@pytest.fixture
def pushes(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(alerting, "notify", lambda **kw: sent.append(kw["title"]) or True)
    return sent


class TestChannels:
    @pytest.fixture(autouse=True)
    def _handlers(self, monkeypatch):
        for name in ("ntfy", "slack", "email"):
            monkeypatch.setitem(notifier.CHANNEL_HANDLERS, name, lambda t, m, p="default": True)

    def test_a_channel_switched_off_is_skipped(self):
        srv.configure_alerts(channels="slack")
        assert notifier.send("t", "m") == {"slack": True}

    def test_an_added_channel_is_used(self):
        srv.configure_alerts(channels="ntfy,email")
        assert notifier.send("t", "m") == {"ntfy": True, "email": True}

    def test_no_channels_means_nothing_is_sent(self):
        srv.configure_alerts(channels="")
        assert notifier.send("t", "m") == {}

    def test_switching_an_event_does_not_freeze_the_env_channels(self, monkeypatch, config_path):
        srv.configure_alerts(model_stale=False)
        assert "channels" not in json.loads(config_path.read_text(encoding="utf-8"))
        monkeypatch.setattr(settings, "ALERT_CHANNELS", "email")
        assert notifier.send("t", "m") == {"email": True}

    @pytest.mark.parametrize("text", ["[]", "{bad", '{"channels": "ntfy", "events": 3}'])
    def test_a_damaged_file_falls_back_and_mutes_nothing(self, config_path, text):
        config_path.write_text(text, encoding="utf-8")
        assert notifier.send("t", "m") == {"ntfy": True, "slack": True}
        assert notifier.event_enabled("pipeline_failed") is True


def _push_errors():
    now = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
    return agentic_queue.send_run_summary_push([], [{"symbol": "BAD", "stage": "x"}], started_at=now, finished_at=now)


class TestEvents:
    def test_pipeline_failed(self, pushes):
        assert _push_errors() == "errors"
        srv.configure_alerts(pipeline_failed=False)
        assert _push_errors() is None
        assert pushes == ["InvestYo ⚠ Errors Detected"]

    def test_model_stale(self, monkeypatch):
        sent = []
        monkeypatch.setattr("observability.alerts.send_alert", lambda **kw: sent.append(kw["dedup_key"]))
        alerting.send_model_staleness_alert("lgbm", 999)
        srv.configure_alerts(model_stale=False)
        alerting.send_model_staleness_alert("lgbm", 999)
        assert sent == ["model_stale_lgbm"]

    def test_signal_fired_mutes_conviction_alerts_only_and_keeps_the_state(self, pushes, monkeypatch, tmp_path):
        monkeypatch.setattr(we, "background_alerts_active", lambda: False)
        monkeypatch.setattr(we, "retry_kept_watch_alerts", lambda: None)
        rules, state = tmp_path / "watch_rules.yaml", tmp_path / "watch_state.json"
        rules.write_text(
            "rules:\n  - {symbol: AAPL, alert_on: action_change}\n"
            "  - {symbol: AAPL, alert_on: conviction_above, threshold: 0.5}\n", encoding="utf-8")

        def run(action, conviction):
            rec = SimpleNamespace(symbol="AAPL", action=action, conviction=conviction,
                                  suggested_position_pct=0.01, rationale="r")
            return [a.rule_type for a in agentic_queue.run_watch_engine(
                [rec], rules_file=rules, state_path=state, dashboard_url=None)]

        srv.configure_alerts(signal_fired=False)
        assert run("HOLD", 0.1) == []
        assert run("BUY", 0.9) == ["action_change"]
        assert len(pushes) == 1
        srv.configure_alerts(signal_fired=True)
        assert run("BUY", 0.9) == []  # that crossing was seen; it does not fire late


def test_the_tool_says_the_pit_audit_switch_has_no_sender():
    assert "no alert is sent for this event yet" in srv.configure_alerts(pit_audit_failed=True)
