"""pipeline/advice_log_step.py: what a cycle saves, and when it saves nothing."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import text

import data.advice_call_store as acs
import pipeline.advice_log_step as step_mod
from data.advice_call_store import AdviceCallStore
from pipeline.advice_log_step import AdviceLogStep
from settings import settings

REAL_CODE_VERSION = step_mod.running_code_version
NOW = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)  # Mon 10:00 ET


class _Clock(datetime):
    at = NOW

    @classmethod
    def now(cls, tz=None):
        return cls.at


@pytest.fixture(autouse=True)
def _fixed_time_and_version(monkeypatch):
    _Clock.at = NOW
    monkeypatch.setattr(step_mod, "datetime", _Clock)
    monkeypatch.setattr(step_mod, "running_code_version", lambda: "abc123")


def _rec(symbol="AAPL", action="BUY", **extra):
    base = dict(
        symbol=symbol, action=action, headline="Watch only: not proven", evidence_status="no_edge", conviction=0.7,
        suggested_position_pct=0.0, suggested_exit_pct=0.0, evaluated_price=100.0, price_source="live_quote",
        key_indicators={"rsi": 50.0, "score": 81.0}, score_components={"rsi": 1.0}, forecast=110.0,
        strategy="Momentum", rationale="Because.", data_quality="OK", synthetic_inputs=False,
    )
    return SimpleNamespace(**{**base, **extra})


def _ctx(recs, **extras):
    return SimpleNamespace(
        force_account=False, recommendations=recs, started_at=datetime(2027, 1, 4, 9, 58),
        macro_dto=SimpleNamespace(market_regime="RISK ON"),
        context_extras={"advisory_overlay_ok": True, "robinhood_positions": {"MSFT": SimpleNamespace(shares=3.0)},
                        "agentic_positions": {"NVDA": object()}, **extras},
    )


def _rows():
    with AdviceCallStore().engine.connect() as conn:
        return {r._mapping["symbol"]: dict(r._mapping) for r in conn.execute(text("select * from advice_calls"))}


def test_saves_every_measured_call_with_its_context():
    ctx = _ctx([_rec(), _rec("MSFT", "HOLD", headline="HOLD"), _rec("NVDA", "SELL", headline="SELL")])
    AdviceLogStep().run(ctx)
    rows = _rows()
    assert ctx.context_extras["advice_calls_logged"] == 3
    aapl = rows["AAPL"]
    assert (aapl["action"], aapl["headline"], aapl["evidence_status"]) == ("BUY", "Watch only: not proven", "no_edge")
    assert (aapl["price"], aapl["score"], aapl["position_pct"]) == (100.0, 81.0, 0.0)
    assert aapl["forecast_30d_pct"] == pytest.approx(0.10)
    assert (aapl["market_regime"], aapl["code_version"], aapl["session_date"]) == ("RISK ON", "abc123", "2027-01-04")
    assert aapl["rationale"] == "Because." and len(aapl["settings_hash"]) == 16
    assert [bool(rows[s]["is_held"]) for s in ("AAPL", "MSFT", "NVDA")] == [False, True, True]


def test_unknown_holdings_are_stored_as_unknown():
    AdviceLogStep().run(_ctx([_rec(), _rec("NVDA")], robinhood_positions=None))
    rows = _rows()
    assert rows["AAPL"]["is_held"] is None
    assert rows["NVDA"]["is_held"] == 1  # known from the Agentic account


def test_a_no_data_hold_is_not_advice():
    AdviceLogStep().run(_ctx([_rec("AAA", "HOLD", synthetic_inputs=True), _rec("BBB", "HOLD", score_components=None)]))
    assert _rows() == {}


def test_the_same_session_is_saved_once():
    AdviceLogStep().run(_ctx([_rec()]))
    AdviceLogStep().run(_ctx([_rec(conviction=0.1)]))
    assert _rows()["AAPL"]["conviction"] == 0.7


def test_a_cycle_that_ends_after_the_close_is_dated_to_the_next_session():
    _Clock.at = datetime(2027, 1, 4, 21, 1, tzinfo=timezone.utc)  # started 09:58, written 16:01 ET
    AdviceLogStep().run(_ctx([_rec()]))
    assert _rows()["AAPL"]["session_date"] == "2027-01-05"


def _abandoned(ctx):
    from pipeline.cycle_abandon import cycle_abandon_event

    cycle_abandon_event(ctx).set()


@pytest.mark.parametrize("why", ["off", "dry_run", "overlay_failed", "abandoned", "synthetic", "no_calendar", "empty"])
def test_saves_nothing_when_the_cycle_is_not_real_advice(monkeypatch, why):
    ctx = _ctx([] if why == "empty" else [_rec()])
    if why == "off":
        monkeypatch.setattr(settings, "ADVICE_LOG_ENABLED", False)
    elif why == "dry_run":
        ctx.force_account = True
    elif why == "overlay_failed":
        ctx.context_extras.pop("advisory_overlay_ok")
    elif why == "abandoned":
        _abandoned(ctx)
    elif why == "synthetic":
        monkeypatch.setattr(step_mod, "should_persist", lambda c: False)
    elif why == "no_calendar":
        monkeypatch.setattr(acs, "base_session_date", lambda now: None)
    AdviceLogStep().run(ctx)
    assert _rows() == {}


def test_a_failing_log_never_breaks_the_cycle_or_touches_the_calls(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(acs.AdviceCallStore, "record_calls", boom)
    rec = _rec()
    before = dict(vars(rec))
    ctx = _ctx([rec])
    AdviceLogStep().run(ctx)
    assert vars(rec) == before and "advice_calls_logged" not in ctx.context_extras


def test_code_version_is_the_checkouts_commit():
    assert REAL_CODE_VERSION() is None or re.fullmatch(r"[0-9a-f]{7,40}(-dirty)?", REAL_CODE_VERSION())
