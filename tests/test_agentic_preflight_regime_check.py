"""Tests for the agentic preflight's opt-in regime re-check (execution/agentic_preflight.py).

Plan: .claude/agent_tools_regime_explainer_and_preflight_check_implementation_plan.md.
Fully offline: the live regime read is always stubbed.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from execution import agentic_preflight as ap
from tests.test_agentic_preflight import (
    NO_OPEN_ORDERS, _cli_args, _iso, cli_env, intent, only, portfolio, positions, queue, quotes_at, run,
)

_ = cli_env  # re-exported fixture

RISK_ON = ap.RegimeNow(0.95, "RISK ON", as_of="2026-11-03T14:58:00+00:00", source="test")
THR = 0.80
FLIP = 0.30


def ctx(regime="RISK ON", **extra):
    return {"regime": regime, **extra}


def run_regime(*intents, regime_now=RISK_ON, thr=THR, flip=FLIP, **kw):
    return run(queue(*intents), regime_now=regime_now,
               hmm_risk_off_block_threshold=thr, hmm_flip_threshold=flip, **kw)


class TestDisabled:
    def test_no_regime_now_means_no_check_and_no_regime_limits(self):
        r = run(queue(intent("AAPL", ctx=ctx("RISK ON"))))
        assert only(r).passed
        assert r.limits["regime_check_enabled"] is False
        assert r.limits["hmm_risk_on_probability_now"] is None
        assert r.limits["hmm_risk_off_block_threshold"] is None

    def test_disabled_ignores_missing_context(self):
        assert only(run(queue(intent("AAPL")))).passed

    def test_regime_at_decision_recorded_even_when_disabled(self):
        assert only(run(queue(intent("AAPL", ctx=ctx("NEUTRAL"))))).regime_at_decision == "NEUTRAL"


class TestEnabled:
    def test_risk_on_same_regime_passes(self):
        r = run_regime(intent("AAPL", ctx=ctx("RISK ON")))
        v = only(r)
        assert v.passed and v.reasons == []
        assert r.limits["regime_check_enabled"] is True
        assert r.limits["hmm_risk_on_probability_now"] == 0.95
        assert r.limits["hmm_risk_off_now"] == pytest.approx(0.05)
        assert r.limits["hmm_risk_off_block_threshold"] == THR
        assert r.limits["market_regime_now"] == "RISK ON"
        assert r.limits["regime_source"] == "test"

    def test_risk_off_above_threshold_vetoes(self):
        v = only(run_regime(intent("AAPL", ctx=ctx("NEUTRAL")),
                            regime_now=ap.RegimeNow(0.002, "NEUTRAL")))
        assert v.reasons == [ap.REGIME_RISK_OFF] and not v.passed

    def test_risk_off_equal_to_threshold_passes_like_the_gate(self):
        # risk-off = 1 - 0.25 = 0.75 vs threshold 0.75: the gate's strict ">" lets it through
        v = only(run_regime(intent("AAPL", ctx=ctx("NEUTRAL")),
                            regime_now=ap.RegimeNow(0.25, "NEUTRAL"), thr=0.75))
        assert v.passed

    def test_threshold_defaults_to_settings(self, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.5, raising=False)
        monkeypatch.setattr(settings, "HMM_RISK_ON_DOWNGRADE_THRESHOLD", 0.3, raising=False)
        r = run(queue(intent("AAPL", ctx=ctx("NEUTRAL"))), regime_now=ap.RegimeNow(0.4, "NEUTRAL"))
        assert only(r).reasons == [ap.REGIME_RISK_OFF]   # 0.6 > 0.5
        assert r.limits["hmm_risk_off_block_threshold"] == 0.5
        assert r.limits["hmm_flip_threshold"] == 0.3


class TestFailClosed:
    @pytest.mark.parametrize("p", [None, float("nan"), 1.5, -0.1, "x"])
    def test_probability_unavailable_or_invalid_vetoes(self, p):
        v = only(run_regime(intent("AAPL", ctx=ctx("RISK ON")), regime_now=ap.RegimeNow(p, "RISK ON")))
        assert ap.REGIME_UNAVAILABLE in v.reasons and not v.passed

    def test_threshold_unavailable_vetoes(self, monkeypatch):
        monkeypatch.setattr(ap, "_settings_default", lambda name: None)
        v = only(run(queue(intent("AAPL", ctx=ctx("RISK ON"))), regime_now=RISK_ON,
                     max_notional=500.0, max_position_weight=1.0, max_portfolio_gross=2.0,
                     max_portfolio_heat=1.0))
        assert ap.REGIME_UNAVAILABLE in v.reasons

    def test_live_regime_label_unavailable_vetoes(self):
        v = only(run_regime(intent("AAPL", ctx=ctx("RISK ON")), regime_now=ap.RegimeNow(0.95, None)))
        assert v.reasons == [ap.REGIME_FLIP_UNVERIFIABLE]

    @pytest.mark.parametrize("context", [None, {}, {"regime": None}, {"regime": "SIDEWAYS"}])
    def test_decision_regime_missing_or_unknown_vetoes(self, context):
        v = only(run_regime(intent("AAPL", ctx=context)))
        assert v.reasons == [ap.REGIME_FLIP_UNVERIFIABLE]

    def test_failed_read_vetoes_with_both_reasons(self):
        v = only(run_regime(intent("AAPL", ctx=ctx("RISK ON")),
                            regime_now=ap.RegimeNow(None, None, error="boom")))
        assert v.reasons == [ap.REGIME_UNAVAILABLE, ap.REGIME_FLIP_UNVERIFIABLE]


class TestFlip:
    @pytest.mark.parametrize("then,now", [("RISK ON", "NEUTRAL"), ("RISK ON", "RECESSION"),
                                          ("NEUTRAL", "CREDIT EVENT"), ("CREDIT EVENT", "RECESSION")])
    def test_regime_worsened_vetoes(self, then, now):
        v = only(run_regime(intent("AAPL", ctx=ctx(then)), regime_now=ap.RegimeNow(0.95, now)))
        assert v.reasons == [ap.REGIME_FLIPPED_RISK_OFF]

    @pytest.mark.parametrize("then,now", [("NEUTRAL", "RISK ON"), ("NEUTRAL", "NEUTRAL"),
                                          ("RECESSION", "NEUTRAL")])
    def test_same_or_better_regime_passes(self, then, now):
        assert only(run_regime(intent("AAPL", ctx=ctx(then)), regime_now=ap.RegimeNow(0.95, now))).passed

    def test_labels_are_normalised(self):
        assert only(run_regime(intent("AAPL", ctx=ctx(" risk  on ")),
                               regime_now=ap.RegimeNow(0.95, "RISK ON"))).passed

    def test_decision_probability_crossing_below_flip_threshold_vetoes(self):
        # same label (rules regime NEUTRAL hides the HMM move) but p fell 0.6 -> 0.25 < 0.30
        v = only(run_regime(intent("AAPL", ctx=ctx("NEUTRAL", hmm_risk_on_probability=0.6)),
                            regime_now=ap.RegimeNow(0.25, "NEUTRAL"), thr=0.9))
        assert v.reasons == [ap.REGIME_FLIPPED_RISK_OFF]

    def test_decision_probability_already_below_flip_does_not_flip(self):
        v = only(run_regime(intent("AAPL", ctx=ctx("NEUTRAL", hmm_risk_on_probability=0.2)),
                            regime_now=ap.RegimeNow(0.25, "NEUTRAL"), thr=0.9))
        assert v.passed

    def test_risk_off_and_flip_both_reported_once(self):
        v = only(run_regime(intent("AAPL", ctx=ctx("RISK ON", hmm_risk_on_probability=0.99)),
                            regime_now=ap.RegimeNow(0.01, "NEUTRAL")))
        assert v.reasons == [ap.REGIME_RISK_OFF, ap.REGIME_FLIPPED_RISK_OFF]


class TestSellPassthrough:
    @pytest.mark.parametrize("regime_now", [ap.RegimeNow(None, None), ap.RegimeNow(0.0, "RECESSION")])
    def test_sell_never_vetoed_by_regime(self, regime_now):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("AAPL", 5, 5)))
        v = only(run_regime(intent("AAPL", side="sell", qty=2, notional=None, ctx=ctx("RISK ON")),
                            regime_now=regime_now, acct=acct))
        assert not any(r.startswith("regime_") for r in v.reasons)
        assert v.passed

    def test_mixed_queue_vetoes_only_the_buy(self):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("MSFT", 5, 5)))
        r = run_regime(intent("AAPL", ctx=ctx("RISK ON")),
                       intent("MSFT", side="sell", qty=1, notional=None, ctx=ctx("RISK ON")),
                       regime_now=ap.RegimeNow(0.0, "NEUTRAL"), acct=acct)
        buy, sell = r.verdicts
        assert ap.REGIME_RISK_OFF in buy.reasons and not buy.passed
        assert sell.passed


class TestHelpers:
    def test_level_reasons(self):
        assert ap.regime_level_reasons(ap.RegimeNow(0.9, "RISK ON"), 0.8) == []
        assert ap.regime_level_reasons(ap.RegimeNow(0.1, "RISK ON"), 0.8) == [ap.REGIME_RISK_OFF]
        assert ap.regime_level_reasons(ap.RegimeNow(0.9, "RISK ON"), None) == [ap.REGIME_UNAVAILABLE]

    def test_flip_with_decision_probability_but_no_live_probability(self):
        assert ap.regime_flip_reasons({"regime": "RISK ON", "hmm_risk_on_probability": 0.9},
                                      ap.RegimeNow(None, "RISK ON"), 0.3) == [ap.REGIME_UNAVAILABLE]


def _cli_setup(tmp_path, ctx_regime="RISK ON"):
    """A queue with one BUY that passes every other CLI check (same shape as the
    existing CLI tests in tests/test_agentic_preflight.py)."""
    now = datetime.now(timezone.utc)
    (tmp_path / "execution_queue.json").write_text(json.dumps(queue(
        intent("F", notional=100, ctx=ctx(ctx_regime, decision_price=12.34)),
        generated=now - timedelta(minutes=2), sectors={"F": "Consumer Cyclical"})))
    files = {"portfolio": portfolio(total="1000", bp="1000"), "positions": positions(),
             "quotes": quotes_at(_iso(now - timedelta(minutes=1)), F=12.34),
             "approvals": {"data": {"approvals": []}}, "open-orders": NO_OPEN_ORDERS}
    return _cli_args(tmp_path, files, ["--no-write"])


class TestCli:
    def _verdict(self, capsys):
        out = json.loads(capsys.readouterr().out)
        (v,) = out["verdicts"]
        return out, v

    def test_setting_off_by_default_no_read(self, cli_env, monkeypatch, capsys):
        from settings import settings
        assert settings.AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED is False
        monkeypatch.setattr(ap, "_live_regime_now", lambda: pytest.fail("must not read when off"))
        assert ap.main(_cli_setup(cli_env)) == 0
        out, v = self._verdict(capsys)
        assert out["limits"]["regime_check_enabled"] is False
        assert not any(r.startswith("regime_") for r in v["reasons"])

    def test_setting_on_risk_off_vetoes(self, cli_env, monkeypatch, capsys):
        from settings import settings
        monkeypatch.setattr(settings, "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED", True, raising=False)
        monkeypatch.setattr(settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.8, raising=False)
        monkeypatch.setattr(ap, "_live_regime_now", lambda: ap.RegimeNow(0.002, "NEUTRAL", source="stub"))
        assert ap.main(_cli_setup(cli_env)) == 0
        out, v = self._verdict(capsys)
        assert out["limits"]["regime_check_enabled"] is True
        assert out["limits"]["regime_source"] == "stub"
        assert ap.REGIME_RISK_OFF in v["reasons"] and ap.REGIME_FLIPPED_RISK_OFF in v["reasons"]
        assert v["regime_at_decision"] == "RISK ON"

    def test_setting_on_reader_raises_fails_closed(self, cli_env, monkeypatch, capsys):
        from settings import settings
        import execution.regime_explainer as rex
        monkeypatch.setattr(settings, "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED", True, raising=False)

        def boom():
            raise RuntimeError("FRED down")
        monkeypatch.setattr(rex, "live_regime_now", boom)
        assert ap.main(_cli_setup(cli_env)) == 0
        out, v = self._verdict(capsys)
        assert ap.REGIME_UNAVAILABLE in v["reasons"] and not v["passed"]
        assert "FRED down" in out["limits"]["regime_error"]

    def test_setting_on_risk_on_passes(self, cli_env, monkeypatch, capsys):
        from settings import settings
        monkeypatch.setattr(settings, "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED", True, raising=False)
        monkeypatch.setattr(ap, "_live_regime_now", lambda: ap.RegimeNow(0.97, "RISK ON"))
        assert ap.main(_cli_setup(cli_env)) == 0
        _, v = self._verdict(capsys)
        assert not any(r.startswith("regime_") for r in v["reasons"])
