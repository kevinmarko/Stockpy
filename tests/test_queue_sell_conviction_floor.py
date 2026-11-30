"""The real-money queue's SELL conviction floor (wiring audit w173, operator 2026-11-30).

The queue used one 0.85 floor for both sides. The advisory gives an ordinary SELL
``conviction_sell`` = 0.65, so RISK REDUCE exits never reached the queue (or the
operator's phone). BUYs keep 0.85; SELLs pass at 0.65, through one helper
(``queue_builder.conviction_floor``) that both the builder and the composer use.
Fully offline; helpers are reused from ``tests/test_agentic_holdings.py``.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from engine.advisory import CONFIG as ADVISORY_CONFIG
from execution import queue_builder as qb
from tests.test_agentic_holdings import _RR, _RTH, _Rec, _Snap, _agentic, _queue_env  # noqa: F401


class TestConvictionFloor:
    def test_buy_keeps_its_floor_and_sell_matches_the_advisory_sell_conviction(self):
        assert qb.conviction_floor("BUY") == 0.85
        assert qb.conviction_floor("SELL") == 0.65
        # The SELL floor is the advisory's own ordinary-SELL conviction, so a
        # plain RISK REDUCE clears it (a change to either side must be deliberate).
        assert qb.conviction_floor("SELL") <= ADVISORY_CONFIG["conviction_sell"]

    def test_sell_floor_is_never_stricter_than_a_lowered_buy_floor(self):
        # The composer passes min_conviction 0.0 after filtering itself.
        assert qb.conviction_floor("SELL", {"min_conviction": 0.0}) == 0.0
        assert qb.conviction_floor("BUY", {"min_conviction": 0.0}) == 0.0

    def test_unset_sell_floor_falls_back_to_the_buy_floor(self, monkeypatch):
        cfg = {k: v for k, v in qb.CONFIG.items() if k != "min_conviction_sell"}
        monkeypatch.setattr(qb, "CONFIG", cfg)
        assert qb.conviction_floor("SELL") == 0.85


class TestBuilder:
    def test_ordinary_risk_reduce_on_agentic_holding_is_queued_as_fraction(self, _queue_env):
        rr = _RR(_Snap({}), [_Rec("F", "SELL", ADVISORY_CONFIG["conviction_sell"], suggested_exit_pct=0.5)])
        (intent,) = qb.build_execution_queue(rr, mode="review", now=_RTH,
                                             agentic_positions={"F": _agentic()})["intents"]
        assert intent["side"] == "sell"
        assert intent["exit_kind"] == "fraction" and intent["exit_fraction"] == 0.5
        assert intent["holding_source"] == "agentic"

    def test_sell_below_the_sell_floor_is_still_dropped(self, _queue_env):
        rr = _RR(_Snap({}), [_Rec("F", "SELL", 0.64)])
        assert qb.build_execution_queue(rr, mode="review", now=_RTH,
                                        agentic_positions={"F": _agentic()})["intents"] == []

    @pytest.mark.parametrize("conviction", [0.65, 0.80, 0.84])
    def test_buy_below_085_is_still_dropped(self, _queue_env, conviction):
        rr = _RR(_Snap({}), [_Rec("F", "BUY", conviction, suggested_position_pct=0.05)])
        assert qb.build_execution_queue(rr, mode="review", now=_RTH)["intents"] == []


class TestCompose:
    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch, tmp_path):
        from settings import settings
        monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path), raising=False)
        monkeypatch.setattr(settings, "ROBINHOOD_EXECUTION_MODE", "review", raising=False)
        monkeypatch.setattr(settings, "ROBINHOOD_MAX_NOTIONAL_PER_ORDER", 0.0, raising=False)
        self.tmp = tmp_path

    def _emit(self, action, conviction, positions):
        from execution.compose import compose_and_emit, write_source
        now = datetime.now(timezone.utc)
        out_dir = self.tmp / "queue"
        write_source("advisory", [{"symbol": "F", "action": action, "conviction": conviction,
                                   "suggested_position_pct": 0.05 if action == "BUY" else 0.0,
                                   "strategy": "advisory", "rationale": "x"}],
                     output_dir=out_dir, now=now)
        path = compose_and_emit(_Snap({}, total_equity=100_000.0), output_dir=out_dir, now=now,
                                agentic_positions=positions)
        return json.loads(path.read_text())["intents"] if path is not None else []

    def test_composer_passes_an_ordinary_sell(self):
        (intent,) = self._emit("SELL", 0.65, {"F": _agentic()})
        assert intent["side"] == "sell" and intent["holding_source"] == "agentic"

    def test_composer_still_drops_a_low_sell_and_a_sub_085_buy(self):
        assert self._emit("SELL", 0.60, {"F": _agentic()}) == []
        assert self._emit("BUY", 0.80, {}) == []
