"""Batch review 16, br001 (operator decision 2026-12-02): a Robinhood queue intent whose
advisory decision was not priced off a live quote is never ``allow_place``.

``decision_price`` anchors the agentic preflight's 3% drift veto. br15-001 re-evaluates a
first-time actionable name on a live quote, but when that retry's quote fails too the
advisory falls back to the stored bar close and the stale anchor reached the queue. The
queue builder now appends ``decision_price_not_live: price_source=<x>`` and holds
``allow_place`` false for any price source other than ``"live_quote"`` (a missing one fails
closed), on the direct and the composed paths; the reason counts as a placeability reason,
never a risk-gate block. Stricter only: a live-priced intent is unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List

import pytest

from execution import agentic_cycle as ac
from execution import agentic_preflight as ap
from execution import queue_builder as qb
from tests.test_advisory_quotes_candidates_only import (  # noqa: F401
    _evaluate,
    _held,
    _market_without_latest_close,
    _passthrough_historical_store,
    _seed,
    _step_ctx,
    step_env,
)
from tests.test_queue_builder import _RTH, _calm_macro, _Pos, _Rec, _rr


@pytest.fixture
def live_cap(monkeypatch):
    monkeypatch.setattr(qb, "_max_notional", lambda: 5000.0)


def _live(rec, *, held=None) -> Dict[str, Any]:
    payload = qb.build_execution_queue(_rr([rec], held=held or {}), mode="live", now=_RTH,
                                       macro_dto=_calm_macro())
    assert payload["n_intents"] == 1
    return payload["intents"][0]


def _held_nvda() -> Dict[str, _Pos]:
    return {"NVDA": _Pos("NVDA", 10, 100.0, 120.0, 1200.0, 200.0)}


class TestQueueHoldsNonLiveDecisions:
    def test_live_quote_sell_is_placeable(self, live_cap):
        i = _live(_Rec("NVDA", "SELL", 0.9), held=_held_nvda())
        assert i["allow_place"] is True
        assert not [r for r in i["gate_reasons"] if r.startswith(ap.DECISION_PRICE_NOT_LIVE)]

    @pytest.mark.parametrize("source", ["bar_close", "unavailable"])
    def test_non_live_source_is_never_placeable(self, live_cap, source):
        i = _live(_Rec("NVDA", "SELL", 0.9, price_source=source), held=_held_nvda())
        assert i["gate_allowed"] is True  # the risk gate's own verdict is untouched
        assert i["allow_place"] is False
        assert f"decision_price_not_live: price_source={source}" in i["gate_reasons"]
        assert i["context"]["price_source"] == source

    def test_bar_close_buy_is_never_placeable(self, live_cap):
        i = _live(_Rec("NVDA", "BUY", 0.95, suggested_position_pct=0.05, price_source="bar_close"))
        assert i["allow_place"] is False
        assert "decision_price_not_live: price_source=bar_close" in i["gate_reasons"]

    def test_a_decision_with_no_price_never_becomes_an_order(self, live_cap):
        """The advisory's real result for a NaN quote plus a missing latest close. A quote
        that raises is already stopped by its PARTIAL conviction (at most 0.6, below both
        floors); a returned NaN kept full conviction. A SELL, because the preflight's own
        missing-price veto covers BUYs only."""
        held = {"NVDA": _held("NVDA")}

        def intents(**market_kw):
            rec = _evaluate(_market_without_latest_close(**market_kw), symbol="NVDA",
                            position=held["NVDA"], signal="SELL")
            return qb.build_execution_queue(_rr([rec], held=held), mode="live", now=_RTH,
                                            macro_dto=_calm_macro())["intents"]

        assert [i["allow_place"] for i in intents()] == [True]  # control: with a quote it queues
        assert intents(price=float("nan")) == []

    def test_missing_source_fails_closed(self, live_cap):
        @dataclass
        class _NoSource:  # a rec shape with no price_source at all
            symbol: str = "NVDA"
            action: str = "SELL"
            conviction: float = 0.9
            suggested_position_pct: float = 0.0
            strategy: str = "Momentum"
            rationale: str = "because"

        i = _live(_NoSource(), held=_held_nvda())
        assert i["context"]["price_source"] is None
        assert i["allow_place"] is False
        assert "decision_price_not_live: price_source=unknown" in i["gate_reasons"]

    def test_review_mode_shows_the_reason_too(self, live_cap):
        payload = qb.build_execution_queue(
            _rr([_Rec("NVDA", "SELL", 0.9, price_source="bar_close")], held=_held_nvda()),
            mode="review", now=_RTH, macro_dto=_calm_macro())
        i = payload["intents"][0]
        assert i["allow_place"] is False
        assert "decision_price_not_live: price_source=bar_close" in i["gate_reasons"]


class TestComposedPath:
    """The live queue is written through execution.compose: the advisory source file
    carries each rec's decision context, and the ComposedIntent has no price_source
    attribute of its own. The gate must read the passed-through context."""

    def _emit(self, tmp_path, monkeypatch, price_source: str):
        from engine.advisory import Recommendation
        from execution.compose import compose_and_emit, write_advisory_source
        from settings import settings
        import execution.kill_switch as ks

        monkeypatch.setattr(settings, "ROBINHOOD_EXECUTION_MODE", "live", raising=False)
        monkeypatch.setattr(settings, "ROBINHOOD_MAX_NOTIONAL_PER_ORDER", 5000.0, raising=False)
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path, raising=False)
        monkeypatch.setattr(ks, "KILL_SWITCH_FILE", tmp_path / "KILL_SWITCH")
        monkeypatch.setattr(ks, "SOFT_HALT_FILE", tmp_path / "SOFT_HALT")
        rec = Recommendation(symbol="NVDA", action="SELL", strategy="t", conviction=0.95,
                             rationale="r", suggested_position_pct=0.0, forecast=None,
                             key_indicators={}, data_quality="OK", price_source=price_source)
        write_advisory_source([rec], output_dir=tmp_path, now=_RTH)
        snap = _rr([], held=_held_nvda()).snapshot
        path = compose_and_emit(snap, output_dir=tmp_path, now=_RTH, macro_dto=_calm_macro())
        assert path is not None
        import json
        from pathlib import Path

        intents = json.loads(Path(path).read_text())["intents"]
        assert [i["symbol"] for i in intents] == ["NVDA"]
        return intents[0]

    def test_composed_live_quote_is_placeable(self, tmp_path, monkeypatch):
        i = self._emit(tmp_path, monkeypatch, "live_quote")
        assert i["context"]["price_source"] == "live_quote"
        assert i["allow_place"] is True

    def test_composed_bar_close_is_held(self, tmp_path, monkeypatch):
        i = self._emit(tmp_path, monkeypatch, "bar_close")
        assert i["context"]["price_source"] == "bar_close"
        assert i["allow_place"] is False
        assert "decision_price_not_live: price_source=bar_close" in i["gate_reasons"]


class TestReasonIsNotARiskGateBlock:
    def test_name_is_registered_once(self):
        assert ap.DECISION_PRICE_NOT_LIVE == "decision_price_not_live"
        assert ap.DECISION_PRICE_NOT_LIVE in ap.NON_RISK_GATE_REASONS
        assert qb.DECISION_PRICE_NOT_LIVE is ap.DECISION_PRICE_NOT_LIVE

    def test_counts_as_a_not_placeable_reason(self):
        intents = [{"gate_allowed": True, "allow_place": False,
                    "gate_reasons": ["decision_price_not_live: price_source=bar_close"]}]
        assert ac.count_not_placeable_reasons(intents) == {"decision_price_not_live": 1}

    def test_never_counted_as_a_gate_block(self):
        intents = [{"gate_allowed": False, "allow_place": False,
                    "gate_reasons": ["hmm_regime: risk-off",
                                     "decision_price_not_live: price_source=bar_close"]}]
        assert ac.count_gate_blocked_checks(intents) == {"hmm_regime": 1}


class TestSecondPassWithoutLiveQuote:
    """End to end: a first-time BUY outside the live-quote set is re-evaluated on a live
    quote (br15-001); when that quote fails too the rec stays on the bar close, the step
    says so, and the queue built from it is not placeable."""

    def test_failed_retry_is_logged_and_held_out_of_the_queue(self, step_env, monkeypatch, live_cap):  # noqa: F811
        from engine.advisory import Recommendation
        import pipeline.production_steps as ps
        from pipeline.production_steps import AdvisoryOverlayStep

        tmp, _ = step_env
        _seed(tmp)
        calls: List[Dict[str, Any]] = []

        def _evaluate(**kw):
            calls.append({"symbol": kw["symbol"], "live_quote": kw.get("live_quote", True)})
            # NEWBUY's live quote always fails: bar close on both passes.
            live = kw.get("live_quote", True) and kw["symbol"] != "NEWBUY"
            action = {"BUYME": "BUY", "NEWBUY": "BUY"}.get(kw["symbol"], "HOLD")
            return Recommendation(symbol=kw["symbol"], action=action, strategy="t", conviction=0.95,
                                  rationale="r", suggested_position_pct=0.05, forecast=None,
                                  key_indicators={}, data_quality="OK",
                                  price_source="live_quote" if live else "bar_close")

        monkeypatch.setattr("engine.advisory.evaluate", _evaluate)
        warnings: List[str] = []

        class _Rec_:
            def warning(self, msg, *a, **_k):
                warnings.append(msg % a if a else msg)

            def __getattr__(self, _name):
                return lambda *a, **k: None

        monkeypatch.setattr(ps, "telemetry", _Rec_())
        signals = {"BUYME": "BUY", "FLAT": "HOLD", "LAST": "HOLD", "NEWBUY": "HOLD"}
        ctx = _step_ctx(list(signals), signals)
        AdvisoryOverlayStep().run(ctx)

        assert [c["live_quote"] for c in calls if c["symbol"] == "NEWBUY"] == [False, True]
        recs = {r.symbol: r for r in ctx.recommendations}
        assert recs["NEWBUY"].price_source == "bar_close"
        assert [w for w in warnings if "NEWBUY" in w and "no live quote on re-evaluation" in w]
        assert not [w for w in warnings if "BUYME" in w and "re-evaluation" in w]

        payload = qb.build_execution_queue(_rr([recs["NEWBUY"]]), mode="live", now=_RTH,
                                           macro_dto=_calm_macro())
        (i,) = payload["intents"]
        assert i["allow_place"] is False
        assert "decision_price_not_live: price_source=bar_close" in i["gate_reasons"]


class TestHeldNonLiveWarning:
    """Batch review 17 br002: a held name whose exit was held for a non-live price (the
    first-pass fallback has no retry) is named in one WARNING per cycle, wherever the queue is
    built from (direct or composed), so the operator sees why the exit did not go out."""

    def _warnings(self, caplog):
        return [r.getMessage() for r in caplog.records
                if r.name == qb.logger.name and r.levelname == "WARNING"
                and DECISION_PRICE_NOT_LIVE_TEXT in r.getMessage()]

    def test_one_warning_names_every_held_symbol_held_for_a_non_live_price(self, live_cap, caplog):
        held = {**_held_nvda(), "AAPL": _Pos("AAPL", 5, 100.0, 120.0, 600.0, 100.0)}
        recs = [_Rec("NVDA", "SELL", 0.9, price_source="bar_close"),
                _Rec("AAPL", "SELL", 0.9, price_source="unavailable"),
                _Rec("MSFT", "BUY", 0.95, suggested_position_pct=0.05, price_source="bar_close")]
        with caplog.at_level("WARNING", logger=qb.logger.name):
            qb.build_execution_queue(_rr(recs, held=held), mode="live", now=_RTH, macro_dto=_calm_macro())
        msgs = self._warnings(caplog)
        assert len(msgs) == 1
        assert "NVDA" in msgs[0] and "AAPL" in msgs[0] and "MSFT" not in msgs[0]

    def test_no_warning_when_every_held_decision_is_live(self, live_cap, caplog):
        with caplog.at_level("WARNING", logger=qb.logger.name):
            qb.build_execution_queue(_rr([_Rec("NVDA", "SELL", 0.9)], held=_held_nvda()),
                                     mode="live", now=_RTH, macro_dto=_calm_macro())
        assert self._warnings(caplog) == []

    def test_unheld_non_live_buy_alone_does_not_warn(self, live_cap, caplog):
        with caplog.at_level("WARNING", logger=qb.logger.name):
            qb.build_execution_queue(
                _rr([_Rec("MSFT", "BUY", 0.95, suggested_position_pct=0.05, price_source="bar_close")]),
                mode="live", now=_RTH, macro_dto=_calm_macro())
        assert self._warnings(caplog) == []


DECISION_PRICE_NOT_LIVE_TEXT = "held for a non-live decision price"
