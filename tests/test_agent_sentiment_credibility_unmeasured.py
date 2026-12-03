"""f0744: engine/agent_sentiment.py invented credibility 0.5 when there was no
news or no scores; it must report None plus a reason."""

from __future__ import annotations

import asyncio

import pytest

import engine.agent_sentiment as ags


class _FakeResponse:
    async def structured_output(self):
        class _Out:
            def model_dump(self_inner):
                return {"sentiment_score": 0.3, "sentiment_intensity": 0.5, "credibility_score": 0.9}
        return _Out()


class _FakeAgent:
    def __init__(self, config):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def chat(self, prompt):
        return _FakeResponse()


@pytest.fixture
def _agent(monkeypatch):
    monkeypatch.setattr(ags, "HAS_ANTIGRAVITY", True)
    monkeypatch.setattr(ags, "Agent", _FakeAgent, raising=False)
    monkeypatch.setattr(ags, "LocalAgentConfig", lambda **kw: object(), raising=False)
    monkeypatch.setattr(ags.settings, "GEMINI_API_KEY", "k", raising=False)


def test_no_news_credibility_is_none_with_reason(_agent, monkeypatch):
    monkeypatch.setattr("signals.news_catalyst.fetch_company_headlines", lambda *a, **k: [])
    out = asyncio.run(ags.analyze_sentiment("AAPL"))
    assert out["credibility_score"] is None
    assert "no recent news" in out["credibility_unavailable"]


def test_no_scores_credibility_is_none_with_reason(_agent, monkeypatch):
    monkeypatch.setattr(
        "signals.news_catalyst.fetch_company_headlines",
        lambda *a, **k: [{"datetime": 1_700_000_000, "headline": "x", "_provider": "p"}],
    )
    monkeypatch.setattr("signals.credibility.score_documents", lambda docs: [])
    out = asyncio.run(ags.analyze_sentiment("AAPL"))
    assert out["credibility_score"] is None
    assert "no scores" in out["credibility_unavailable"]


def test_credibility_runs_off_the_event_loop(_agent, monkeypatch):
    """Batch review 13 (br014): the blocking headline fetch + scoring must run
    in a worker thread, never on the event loop thread."""
    import threading

    seen = {}

    def _measured(ticker):
        seen["thread"] = threading.current_thread()
        return 0.7, None

    monkeypatch.setattr(ags, "_measured_credibility", _measured)

    async def _run():
        seen["loop_thread"] = threading.current_thread()
        return await ags.analyze_sentiment("AAPL")

    out = asyncio.run(_run())
    assert out["credibility_score"] == 0.7
    assert seen["thread"] is not seen["loop_thread"]
