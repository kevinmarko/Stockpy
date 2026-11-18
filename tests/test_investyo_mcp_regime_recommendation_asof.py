"""As-of fields on two read-only MCP tools (review fix, 2026-11-18).

``get_regime_status`` carries the snapshot's ``timestamp`` in its JSON block
(``snapshot_timestamp``, ``snapshot_age_minutes``, ``snapshot_stale``) so an
agent citing ``hmm_risk_on_probability`` can tell a days-old snapshot from
today's; an unparseable or missing timestamp gives ``None`` (never a made-up
age). ``get_recommendation`` carries ``evaluated_at``. Both keep the payload
as the ONE fenced ```json block the capture side parses.

Offline: OUTPUT_DIR is a tmp dir, the kill switch and the advisory engine
are stubbed.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import investyo_mcp_server as srv

_FENCE = re.compile(r"```json\n(.*?)\n```", re.DOTALL)


def _payload(text: str) -> dict:
    blocks = _FENCE.findall(text)
    assert len(blocks) == 1, text
    return json.loads(blocks[0])


class _KS:
    def __init__(self, *a, **k):
        pass

    def is_active(self):
        return False


@pytest.fixture
def out_dir(tmp_path, monkeypatch):
    import execution.kill_switch as ks_mod
    from settings import settings

    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(ks_mod, "GlobalKillSwitch", _KS)
    return tmp_path


def _snapshot(out_dir, **over):
    snap = {"market_regime": "RISK ON", "vix": 14.5, "hmm_risk_on_probability": 0.72,
            "macro_regime_gate_enabled": True}
    snap.update(over)
    (out_dir / "state_snapshot.json").write_text(json.dumps(snap), encoding="utf-8")


class TestRegimeStatusAsOf:
    def test_fresh_snapshot(self, out_dir):
        ts = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        _snapshot(out_dir, timestamp=ts)
        text = srv.get_regime_status()
        p = _payload(text)
        assert p["snapshot_timestamp"] == ts
        assert 29 <= p["snapshot_age_minutes"] <= 32
        assert p["snapshot_stale"] is False
        assert p["snapshot_stale_threshold_minutes"] == srv.REGIME_SNAPSHOT_STALE_MINUTES
        assert p["hmm_risk_on_probability"] == 0.72
        assert "STALE" not in text and "min old" in text

    def test_old_snapshot_is_stale(self, out_dir):
        ts = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        _snapshot(out_dir, timestamp=ts)
        text = srv.get_regime_status()
        p = _payload(text)
        assert p["snapshot_stale"] is True
        assert p["snapshot_age_minutes"] > srv.REGIME_SNAPSHOT_STALE_MINUTES
        assert "STALE" in text

    def test_z_suffix_and_offset_timestamps_parse(self, out_dir):
        ts = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        _snapshot(out_dir, timestamp=ts)
        assert 9 <= _payload(srv.get_regime_status())["snapshot_age_minutes"] <= 12

    @pytest.mark.parametrize("ts", ["not a date", "", "2026-11-18T09:00:00", 12345])
    def test_unparseable_or_naive_timestamp_gives_none(self, out_dir, ts):
        _snapshot(out_dir, timestamp=ts)
        text = srv.get_regime_status()
        p = _payload(text)
        assert p["snapshot_timestamp"] == ts            # the raw value, as found
        assert p["snapshot_age_minutes"] is None and p["snapshot_stale"] is None
        assert "age unknown" in text

    def test_missing_timestamp_field(self, out_dir):
        _snapshot(out_dir)
        p = _payload(srv.get_regime_status())
        assert p["snapshot_available"] is True
        assert p["snapshot_timestamp"] is None
        assert p["snapshot_age_minutes"] is None and p["snapshot_stale"] is None

    def test_no_snapshot(self, out_dir):
        text = srv.get_regime_status()
        p = _payload(text)
        assert p["snapshot_available"] is False
        assert p["snapshot_timestamp"] is None
        assert p["snapshot_age_minutes"] is None and p["snapshot_stale"] is None
        assert "State snapshot unavailable" in text

    def test_non_object_snapshot_is_unavailable_not_a_crash(self, out_dir):
        (out_dir / "state_snapshot.json").write_text("[1, 2]", encoding="utf-8")
        p = _payload(srv.get_regime_status())
        assert p["snapshot_available"] is False and p["snapshot_timestamp"] is None

    def test_payload_is_what_capture_extracts(self, out_dir):
        from execution.agentic_inputs import extract_payload

        ts = datetime.now(timezone.utc).isoformat()
        _snapshot(out_dir, timestamp=ts)
        ok, payload = extract_payload(srv.get_regime_status())
        assert ok and payload["snapshot_timestamp"] == ts


class TestRecommendationEvaluatedAt:
    def _rec(self):
        return SimpleNamespace(symbol="AAPL", action="BUY", strategy="momentum", conviction=0.82,
                               rationale="r", suggested_position_pct=0.03, forecast=155.0,
                               key_indicators={"rsi_2": 5.0}, data_quality="OK")

    def test_payload_has_evaluated_at(self, monkeypatch):
        import data.market_data as md_mod
        import engine.advisory as adv_mod

        monkeypatch.setattr(adv_mod, "evaluate", lambda *a, **k: self._rec())
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: object())
        before = datetime.now(timezone.utc)
        text = srv.get_recommendation("aapl")
        after = datetime.now(timezone.utc)
        p = _payload(text)
        at = datetime.fromisoformat(p["evaluated_at"])
        assert at.tzinfo is not None and at.utcoffset() == timedelta(0)
        assert before <= at <= after
        assert f"Evaluated at: {p['evaluated_at']}" in text
        assert p["action"] == "BUY"
