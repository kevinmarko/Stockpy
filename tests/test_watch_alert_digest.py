"""watch_engine.digest_watch_alerts: a burst goes out as ONE push.

On 2026-12-21 the 10:15 cycle fired 63 watch alerts. Sent one by one they
tripped ntfy's rate limit (two pushes lost to HTTP 429) and made 63 LLM
commentary calls in about a second.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import alerting
import watch_engine as we
from settings import settings


def _change(sym: str, prev: str = "HOLD", curr: str = "BUY", priority: str = "default") -> we.WatchAlert:
    return we.WatchAlert(sym, "action_change", priority, f"InvestYo {sym}", f"{sym}: {prev} → {curr}",
                         f"{prev} → {curr}")


def _conv(sym: str, thr: float = 0.85, priority: str = "default") -> we.WatchAlert:
    return we.WatchAlert(sym, "conviction_above", priority, f"InvestYo {sym}", f"{sym} conv",
                         f"conviction=0.850 ≥ threshold={thr}")


def _burst() -> list:
    alerts = [_change(f"B{i:02d}") for i in range(20)]
    alerts += [_change(f"S{i}", "HOLD", "SELL") for i in range(4)]
    alerts += [_conv(s) for s in ("CNQ", "EOG")]
    return alerts


class TestDigest:
    def test_at_or_below_the_threshold_nothing_changes(self):
        alerts = [_change("A"), _change("B")]
        assert we.digest_watch_alerts(alerts, threshold=5) == alerts
        five = [_change(str(i)) for i in range(5)]
        assert we.digest_watch_alerts(five, threshold=5) == five

    def test_zero_never_digests(self):
        alerts = _burst()
        assert we.digest_watch_alerts(alerts, threshold=0) == alerts

    def test_a_burst_becomes_one_alert_grouped_by_transition(self):
        out = we.digest_watch_alerts(_burst(), threshold=5)
        assert len(out) == 1
        d = out[0]
        assert d.rule_type == we.DIGEST_RULE_TYPE and d.symbol == "*"
        assert d.title == "InvestYo 🔔 26 watch alerts"
        lines = d.message.splitlines()
        assert lines[0] == "26 watch alerts this cycle (24 action change, 2 conviction above)."
        # Largest group first, each member named up to the cap, then "+N more".
        assert lines[1].startswith("HOLD → BUY (20): B00, B01")
        assert lines[1].endswith("+5 more")
        assert "HOLD → SELL (4): S0, S1, S2, S3" in d.message
        assert "Conviction ≥ 0.85 (2): CNQ, EOG" in d.message
        assert d.trigger_detail.startswith("digest of 26:")

    def test_the_digest_takes_the_highest_member_priority(self):
        alerts = [_change(str(i)) for i in range(6)] + [_change("X", priority="high")]
        assert we.digest_watch_alerts(alerts, threshold=5)[0].priority == "high"

    def test_a_huge_burst_stays_under_the_ntfy_message_limit(self):
        alerts = [_change(f"SYM{i:04d}", f"P{i % 40}", f"Q{i % 37}") for i in range(2000)]
        d = we.digest_watch_alerts(alerts, threshold=5)[0]
        assert len(d.message.encode("utf-8")) < 4096
        assert d.message.endswith("(truncated: see the dashboard)")

    def test_threshold_defaults_to_the_setting(self, monkeypatch):
        monkeypatch.setattr(settings, "WATCH_ALERT_DIGEST_THRESHOLD", 3)
        assert len(we.digest_watch_alerts([_change(str(i)) for i in range(4)])) == 1
        monkeypatch.setattr(settings, "WATCH_ALERT_DIGEST_THRESHOLD", 0)
        assert len(we.digest_watch_alerts([_change(str(i)) for i in range(4)])) == 4

    def test_a_digest_bug_sends_the_alerts_one_by_one(self, monkeypatch):
        monkeypatch.setattr(we, "_digest_group", lambda a: (_ for _ in ()).throw(RuntimeError("boom")))
        alerts = _burst()
        assert we.digest_watch_alerts(alerts, threshold=5) == alerts

    def test_the_shipped_default_digests_a_burst(self):
        assert type(settings).model_fields["WATCH_ALERT_DIGEST_THRESHOLD"].default == 5


class TestNoLlmForADigest:
    def test_commentary_is_never_requested_for_a_digest(self, monkeypatch):
        monkeypatch.setattr(settings, "LLM_COMMENTARY_ENABLED", True)
        called = []
        import llm.commentary as lc

        monkeypatch.setattr(lc, "generate_alert_commentary", lambda **kw: called.append(kw))
        d = we.digest_watch_alerts(_burst(), threshold=5)[0]
        assert we._fetch_alert_commentary(d) is None
        assert called == []


class TestRunWatchEngineSendsOnePush:
    def test_a_burst_is_one_push(self, monkeypatch, tmp_path):
        from pipeline import agentic_queue

        pushes = []
        monkeypatch.setattr(alerting, "notify", lambda **kw: pushes.append(kw) or True)
        monkeypatch.setattr(settings, "WATCH_ALERT_DIGEST_THRESHOLD", 5)
        monkeypatch.setattr(we, "background_alerts_active", lambda: False)
        monkeypatch.setattr(we, "retry_kept_watch_alerts", lambda: None)
        rules = tmp_path / "watch_rules.yaml"
        rules.write_text("rules:\n  - symbol: \"*\"\n    alert_on: action_change\n")
        state = tmp_path / "watch_state.json"

        def recs(action):
            return [SimpleNamespace(symbol=f"S{i:02d}", action=action, conviction=0.6,
                                    suggested_position_pct=0.01, rationale="r") for i in range(12)]

        agentic_queue.run_watch_engine(recs("HOLD"), rules_file=rules, state_path=state, dashboard_url=None)
        assert pushes == []  # first sighting sets the baseline
        out = agentic_queue.run_watch_engine(recs("BUY"), rules_file=rules, state_path=state,
                                             dashboard_url=None)
        assert len(out) == 12  # every alert was evaluated and is returned
        assert len(pushes) == 1  # but only one push went out
        assert pushes[0]["title"] == "InvestYo 🔔 12 watch alerts"
        assert "HOLD → BUY (12)" in pushes[0]["message"]
