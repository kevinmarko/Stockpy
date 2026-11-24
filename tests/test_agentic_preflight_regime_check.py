"""Tests for the agentic preflight's opt-in regime re-check (execution/agentic_preflight.py).

Plan: .claude/agent_tools_regime_explainer_and_preflight_check_implementation_plan.md.
Fully offline: the live regime read is always stubbed.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from execution import agentic_preflight as ap
from tests.test_agentic_preflight import (
    NO_OPEN_ORDERS, NOW, _cli_args, _iso, cli_env, intent, only, portfolio, positions, queue, quotes_at,
    run,
)


@pytest.fixture(autouse=True)
def _pin_hmm_regime_gate_block_mode(monkeypatch):
    """This module tests the HMM risk-off VETO, which since 2026-11-23 exists
    only in HMM_REGIME_GATE_MODE="block" (the default "size_down" sizes BUYs
    down instead; tests/test_bear_regime_size_down.py covers that mode)."""
    from settings import settings as _s
    monkeypatch.setattr(_s, "HMM_REGIME_GATE_MODE", "block")


_ = cli_env  # re-exported fixture

#: The last SPY bar of a fresh reading for the pure ``run`` tests (``NOW`` is 2026-11-03).
BAR = "2026-11-03"
RISK_ON = ap.RegimeNow(0.95, "RISK ON", as_of="2026-11-03T14:58:00+00:00", source="test",
                       data_as_of=BAR)
THR = 0.80
FLIP = 0.30


def rn(p, label, **kw):
    """A reading with fresh data for ``NOW`` (override ``data_as_of`` to test staleness)."""
    kw.setdefault("data_as_of", BAR)
    return ap.RegimeNow(p, label, **kw)


def today_bar(days_ago=0):
    """A last-bar date relative to the wall clock (US/Eastern), for CLI tests whose
    ``now`` is the real clock."""
    from zoneinfo import ZoneInfo
    return (datetime.now(ZoneInfo("America/New_York")).date() - timedelta(days=days_ago)).isoformat()


def rn_today(p, label, **kw):
    kw.setdefault("data_as_of", today_bar())
    return ap.RegimeNow(p, label, **kw)


def ctx(regime="RISK ON", **extra):
    return {"regime": regime, **extra}


def run_regime(*intents, regime_now=RISK_ON, thr=THR, flip=FLIP, **kw):
    return run(queue(*intents), regime_now=regime_now,
               hmm_risk_off_block_threshold=thr, hmm_flip_threshold=flip, **kw)


REGIME_LIMIT_KEYS = {"regime_check_enabled", "hmm_risk_on_probability_now", "hmm_risk_off_now",
                     "hmm_risk_off_block_threshold", "hmm_flip_threshold", "market_regime_now",
                     "regime_as_of", "regime_source", "regime_error", "regime_data_as_of",
                     "regime_data_age_days", "regime_data_max_age_days", "hmm_regime_gate_mode"}

#: preflight.json for :func:`golden_scenario`, produced by the PRE-CHANGE module
#: (execution/agentic_preflight.py at 1527d1c9, before the regime re-check existed).
GOLDEN = Path(__file__).parent / "fixtures" / "agentic_preflight_regime_check_flag_off.golden"


def golden_scenario(mod):
    """A fixed preflight exercising buys, a sell, sectors, spread/drift, open orders,
    the daily-loss check and quote age; every parameter passed so no setting is read.
    Works against both the pre-change and the current module (``mod``)."""
    q = queue(intent("AAPL", notional=300.0, ctx={"regime": "RISK ON", "decision_price": 100.0,
                                                 "buy_range": "Buy Zone: $95.00 - $99.00"}),
              intent("MSFT", notional=100.0, conviction=0.5),
              intent("F", side="sell", qty=2, notional=None, ctx={"regime": "NEUTRAL"}),
              sectors={"AAPL": "Technology", "MSFT": "Technology", "F": "Consumer Cyclical"})
    acct = mod.AccountState.from_mcp(portfolio(total="1000", equity="50", bp="950"),
                                     positions(("F", 4, 4, 10.0)))
    qts = mod.quotes_from_mcp(quotes_at("2026-11-03T14:59:00Z", AAPL=100.0, MSFT=50.0, F=12.5))
    report = mod.preflight(
        q, acct, qts, now=NOW, kill_switch_active=False, max_notional=500.0,
        max_position_weight=0.5, max_portfolio_gross=2.0, max_portfolio_heat=1.0,
        max_quote_age_minutes=15.0, market_open=True, max_spread_bps=50.0, max_drift_pct=3.0,
        open_orders=mod.read_open_orders(NO_OPEN_ORDERS), max_positions_per_sector=2,
        max_daily_loss_pct=2.0)
    return json.loads(json.dumps(report.to_dict(), sort_keys=True))


class TestDisabled:
    def test_no_regime_now_means_no_check_and_no_regime_keys(self):
        r = run(queue(intent("AAPL", ctx=ctx("RISK ON"))))
        assert only(r).passed
        assert not REGIME_LIMIT_KEYS & set(r.limits)
        assert "regime_at_decision" not in r.to_dict()["verdicts"][0]

    # test_disabled_ignores_missing_context: merged into
    # tests/test_agentic_preflight.py::TestPerIntent::test_every_opt_in_check_is_off_by_default
    # (identical body; that test runs under both HMM_REGIME_GATE_MODE values, this
    # module's autouse pin only covered "block").

    def test_regime_at_decision_not_set_when_disabled(self):
        assert only(run(queue(intent("AAPL", ctx=ctx("NEUTRAL"))))).regime_at_decision is None

    def test_flag_off_output_equals_pre_change_golden(self):
        """With the check off, preflight.json is exactly what the module produced
        before the regime re-check was added — apart from the two always-present
        limits added by the 2026-11-18 review fixes (soft halt, ledger readability),
        pinned here at their defaults so the golden file keeps its provenance."""
        got = golden_scenario(ap)
        assert got["limits"].pop("soft_halt_active") is False
        assert got["limits"].pop("ledger_readable") is True
        assert got == json.loads(GOLDEN.read_text())

    def test_flag_on_adds_only_the_regime_keys(self):
        on = run(queue(intent("AAPL", ctx=ctx("RISK ON"))), regime_now=RISK_ON,
                 hmm_risk_off_block_threshold=THR, hmm_flip_threshold=FLIP)
        off = run(queue(intent("AAPL", ctx=ctx("RISK ON"))))
        assert set(on.limits) - set(off.limits) == REGIME_LIMIT_KEYS
        assert set(on.to_dict()["verdicts"][0]) - set(off.to_dict()["verdicts"][0]) == {"regime_at_decision"}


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
                            regime_now=rn(0.002, "NEUTRAL")))
        assert v.reasons == [ap.REGIME_RISK_OFF] and not v.passed

    def test_risk_off_equal_to_threshold_passes_like_the_gate(self):
        # risk-off = 1 - 0.25 = 0.75 vs threshold 0.75: the gate's strict ">" lets it through
        v = only(run_regime(intent("AAPL", ctx=ctx("NEUTRAL")),
                            regime_now=rn(0.25, "NEUTRAL"), thr=0.75))
        assert v.passed

    def test_threshold_defaults_to_settings(self, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.5, raising=False)
        monkeypatch.setattr(settings, "HMM_RISK_ON_DOWNGRADE_THRESHOLD", 0.3, raising=False)
        r = run(queue(intent("AAPL", ctx=ctx("NEUTRAL"))), regime_now=rn(0.4, "NEUTRAL"))
        assert only(r).reasons == [ap.REGIME_RISK_OFF]   # 0.6 > 0.5
        assert r.limits["hmm_risk_off_block_threshold"] == 0.5
        assert r.limits["hmm_flip_threshold"] == 0.3


class TestFailClosed:
    @pytest.mark.parametrize("p", [None, float("nan"), 1.5, -0.1, "x"])
    def test_probability_unavailable_or_invalid_vetoes(self, p):
        v = only(run_regime(intent("AAPL", ctx=ctx("RISK ON")), regime_now=rn(p, "RISK ON")))
        assert ap.REGIME_UNAVAILABLE in v.reasons and not v.passed

    def test_threshold_unavailable_vetoes(self, monkeypatch):
        monkeypatch.setattr(ap, "_settings_default", lambda name: None)
        v = only(run(queue(intent("AAPL", ctx=ctx("RISK ON"))), regime_now=RISK_ON,
                     max_notional=500.0, max_position_weight=1.0, max_portfolio_gross=2.0,
                     max_portfolio_heat=1.0))
        assert ap.REGIME_UNAVAILABLE in v.reasons

    def test_live_regime_label_unavailable_vetoes(self):
        v = only(run_regime(intent("AAPL", ctx=ctx("RISK ON")), regime_now=rn(0.95, None)))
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
        v = only(run_regime(intent("AAPL", ctx=ctx(then)), regime_now=rn(0.95, now)))
        assert v.reasons == [ap.REGIME_FLIPPED_RISK_OFF]

    @pytest.mark.parametrize("then,now", [("NEUTRAL", "RISK ON"), ("NEUTRAL", "NEUTRAL"),
                                          ("RECESSION", "NEUTRAL")])
    def test_same_or_better_regime_passes(self, then, now):
        assert only(run_regime(intent("AAPL", ctx=ctx(then)), regime_now=rn(0.95, now))).passed

    def test_labels_are_normalised(self):
        assert only(run_regime(intent("AAPL", ctx=ctx(" risk  on ")),
                               regime_now=rn(0.95, "RISK ON"))).passed

    def test_decision_probability_crossing_below_flip_threshold_vetoes(self):
        # same label (rules regime NEUTRAL hides the HMM move) but p fell 0.6 -> 0.25 < 0.30
        v = only(run_regime(intent("AAPL", ctx=ctx("NEUTRAL", hmm_risk_on_probability=0.6)),
                            regime_now=rn(0.25, "NEUTRAL"), thr=0.9))
        assert v.reasons == [ap.REGIME_FLIPPED_RISK_OFF]

    def test_decision_probability_already_below_flip_does_not_flip(self):
        v = only(run_regime(intent("AAPL", ctx=ctx("NEUTRAL", hmm_risk_on_probability=0.2)),
                            regime_now=rn(0.25, "NEUTRAL"), thr=0.9))
        assert v.passed

    def test_risk_off_and_flip_both_reported_once(self):
        v = only(run_regime(intent("AAPL", ctx=ctx("RISK ON", hmm_risk_on_probability=0.99)),
                            regime_now=rn(0.01, "NEUTRAL")))
        assert v.reasons == [ap.REGIME_RISK_OFF, ap.REGIME_FLIPPED_RISK_OFF]


class TestSellPassthrough:
    @pytest.mark.parametrize("regime_now", [ap.RegimeNow(None, None), rn(0.0, "RECESSION")])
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
                       regime_now=rn(0.0, "NEUTRAL"), acct=acct)
        buy, sell = r.verdicts
        assert ap.REGIME_RISK_OFF in buy.reasons and not buy.passed
        assert sell.passed


class TestHelpers:
    def test_level_reasons(self):
        assert ap.regime_level_reasons(rn(0.9, "RISK ON"), 0.8, now=NOW) == []
        assert ap.regime_level_reasons(rn(0.1, "RISK ON"), 0.8, now=NOW) == [ap.REGIME_RISK_OFF]
        assert ap.regime_level_reasons(rn(0.9, "RISK ON"), None, now=NOW) == [ap.REGIME_UNAVAILABLE]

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

    def test_setting_off_no_read(self, cli_env, monkeypatch, capsys):
        # Default is on since 2026-11-21; conftest's baseline pins it off here.
        from settings import settings
        assert settings.AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED is False
        monkeypatch.setattr(ap, "_live_regime_now", lambda: pytest.fail("must not read when off"))
        assert ap.main(_cli_setup(cli_env)) == 0
        out, v = self._verdict(capsys)
        assert not REGIME_LIMIT_KEYS & set(out["limits"])
        assert "regime_at_decision" not in v
        assert not any(r.startswith("regime_") for r in v["reasons"])

    def test_setting_on_risk_off_vetoes(self, cli_env, monkeypatch, capsys):
        from settings import settings
        monkeypatch.setattr(settings, "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED", True, raising=False)
        monkeypatch.setattr(settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.8, raising=False)
        monkeypatch.setattr(ap, "_live_regime_now", lambda: rn_today(0.002, "NEUTRAL", source="stub"))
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
        monkeypatch.setattr(ap, "_live_regime_now", lambda: rn_today(0.97, "RISK ON"))
        assert ap.main(_cli_setup(cli_env)) == 0
        _, v = self._verdict(capsys)
        assert not any(r.startswith("regime_") for r in v["reasons"])

    def test_e2e_macro_data_unavailable_with_real_hmm_only_flip_unverifiable(self, cli_env, monkeypatch,
                                                                             capsys):
        """Real path: settings on -> _live_regime_now -> regime_explainer.live_regime_now ->
        a real MacroEconomicDTO with data_unavailable=True but a measured HMM risk-on 0.95.
        The HMM level check passes; the regime label is not a measurement, so the only
        veto is regime_flip_unverifiable."""
        from dto_models import MacroEconomicDTO
        from settings import settings
        import execution.regime_explainer as rex
        monkeypatch.setattr(settings, "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED", True, raising=False)
        monkeypatch.setattr(settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.8, raising=False)
        dto = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=3.0,
                               vix_value=18.0, sahm_rule_indicator=0.0, hmm_risk_on_probability=0.95,
                               data_unavailable=True, hmm_data_as_of=today_bar())
        monkeypatch.setattr(rex, "read_live_regime",
                            lambda: rex.LiveRegime("2026-11-16T15:00:00+00:00", dto, None))
        assert ap.main(_cli_setup(cli_env)) == 0
        out, v = self._verdict(capsys)
        assert [r for r in v["reasons"] if r.startswith("regime_")] == [ap.REGIME_FLIP_UNVERIFIABLE]
        assert out["limits"]["hmm_risk_on_probability_now"] == 0.95
        assert out["limits"]["market_regime_now"] is None
        assert out["limits"]["regime_source"] == rex.LIVE_SOURCE
        assert not v["passed"]


class TestLiveReadDeadline:
    def test_timeout_returns_unavailable_reading(self, monkeypatch):
        import execution.regime_explainer as rex
        release = threading.Event()

        def hang(*_a, **_k):
            release.wait(5)
            return rn(0.99, "RISK ON")
        monkeypatch.setattr(rex, "live_regime_now", hang)
        try:
            rn = ap._live_regime_now(timeout_s=0.05)
        finally:
            release.set()
        assert (rn.hmm_risk_on_probability, rn.market_regime) == (None, None)
        assert "timed out after 0.05s" in rn.error
        # ...and that reading vetoes every BUY
        v = only(run_regime(intent("AAPL", ctx=ctx("RISK ON")), regime_now=rn))
        assert v.reasons == [ap.REGIME_UNAVAILABLE, ap.REGIME_FLIP_UNVERIFIABLE]

    def test_deadline_reuses_data_fetch_task_timeout(self, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "DATA_FETCH_TASK_TIMEOUT_SECONDS", 42.0, raising=False)
        assert ap._regime_read_timeout_s() == 42.0
        monkeypatch.setattr(ap, "_settings_default", lambda name: None)
        assert ap._regime_read_timeout_s() == ap._REGIME_READ_FALLBACK_TIMEOUT_S

    def test_fast_read_returns_value(self, monkeypatch):
        import execution.regime_explainer as rex
        monkeypatch.setattr(rex, "live_regime_now", lambda: rn(0.9, "RISK ON", source="s"))
        assert ap._live_regime_now(timeout_s=5) == rn(0.9, "RISK ON", source="s")

    def test_cli_timeout_vetoes_buys(self, cli_env, monkeypatch, capsys):
        from settings import settings
        import execution.regime_explainer as rex
        monkeypatch.setattr(settings, "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED", True, raising=False)
        monkeypatch.setattr(settings, "DATA_FETCH_TASK_TIMEOUT_SECONDS", 0.05, raising=False)
        release = threading.Event()
        monkeypatch.setattr(rex, "live_regime_now", lambda: (release.wait(5), rn(1.0, "RISK ON"))[1])
        try:
            assert ap.main(_cli_setup(cli_env)) == 0
        finally:
            release.set()
        out = json.loads(capsys.readouterr().out)
        (v,) = out["verdicts"]
        assert ap.REGIME_UNAVAILABLE in v["reasons"] and not v["passed"]
        assert "timed out" in out["limits"]["regime_error"]


class TestRegimeFlagUnreadable:
    def test_unreadable_flag_logs_error_and_stays_off(self, monkeypatch, caplog):
        import settings as settings_module

        class _Broken:
            def __getattr__(self, name):
                raise RuntimeError("settings broken")
        monkeypatch.setattr(settings_module, "settings", _Broken())
        with caplog.at_level(logging.ERROR, logger=ap.logger.name):
            assert ap._regime_check_enabled() is False
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert errors and "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED unreadable" in errors[0].getMessage()


class TestDataStaleness:
    """The live reading's data as-of (last SPY bar the HMM was fitted on) is
    checked against ``now``: older than REGIME_DATA_MAX_AGE_DAYS, or unknown,
    vetoes BUYs (fail closed). ``as_of`` (the wall-clock read time) is not used."""

    def test_limit_boundary(self):
        limit = ap.REGIME_DATA_MAX_AGE_DAYS
        ok = (NOW - timedelta(days=limit)).date().isoformat()
        old = (NOW - timedelta(days=limit + 1)).date().isoformat()
        assert only(run_regime(intent("AAPL", ctx=ctx("RISK ON")), regime_now=rn(0.95, "RISK ON",
                                                                              data_as_of=ok))).passed
        v = only(run_regime(intent("AAPL", ctx=ctx("RISK ON")),
                            regime_now=rn(0.95, "RISK ON", data_as_of=old)))
        assert v.reasons == [ap.REGIME_DATA_STALE] and not v.passed

    def test_fresh_wall_clock_does_not_hide_stale_bars(self):
        """The bug this closes: a reading taken just now on week-old cached bars."""
        stale = rn(0.95, "RISK ON", as_of=NOW.isoformat(), data_as_of="2026-10-27")
        r = run_regime(intent("AAPL", ctx=ctx("RISK ON")), regime_now=stale)
        assert only(r).reasons == [ap.REGIME_DATA_STALE]
        assert r.limits["regime_as_of"] == NOW.isoformat()
        assert r.limits["regime_data_as_of"] == "2026-10-27"
        assert r.limits["regime_data_age_days"] == 7
        assert r.limits["regime_data_max_age_days"] == ap.REGIME_DATA_MAX_AGE_DAYS

    @pytest.mark.parametrize("data_as_of", [None, "", "not-a-date", "2026-11-04"])
    def test_unknown_or_future_data_date_vetoes(self, data_as_of):
        v = only(run_regime(intent("AAPL", ctx=ctx("RISK ON")),
                            regime_now=rn(0.95, "RISK ON", data_as_of=data_as_of)))
        assert v.reasons == [ap.REGIME_DATA_AGE_UNKNOWN] and not v.passed

    def test_risk_off_and_stale_both_reported(self):
        v = only(run_regime(intent("AAPL", ctx=ctx("NEUTRAL")),
                            regime_now=rn(0.01, "NEUTRAL", data_as_of="2026-10-01")))
        assert v.reasons == [ap.REGIME_RISK_OFF, ap.REGIME_DATA_STALE]

    def test_failed_read_reports_unavailable_only(self):
        v = only(run_regime(intent("AAPL", ctx=ctx("RISK ON")),
                            regime_now=ap.RegimeNow(None, None, error="boom", data_as_of="2026-10-01")))
        assert v.reasons == [ap.REGIME_UNAVAILABLE, ap.REGIME_FLIP_UNVERIFIABLE]

    def test_sell_never_vetoed_by_stale_data(self):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("AAPL", 5, 5)))
        v = only(run_regime(intent("AAPL", side="sell", qty=2, notional=None, ctx=ctx("RISK ON")),
                            regime_now=rn(0.95, "RISK ON", data_as_of=None), acct=acct))
        assert v.passed and not any(r.startswith("regime_") for r in v.reasons)

    def test_flag_off_ignores_data_date(self):
        r = run(queue(intent("AAPL", ctx=ctx("RISK ON"))))
        assert only(r).passed and "regime_data_as_of" not in r.limits

    def test_age_is_measured_on_the_us_eastern_date(self):
        # 01:00 UTC on 11-04 is still 11-03 in New York: a 11-03 bar is 0 days old
        late = datetime(2026, 11, 4, 1, 0, tzinfo=timezone.utc)
        assert ap.regime_data_age_days("2026-11-03", late) == 0
        # a timestamp is dated in New York too (03:00 UTC 11-04 -> 11-03 ET)
        assert ap.regime_data_age_days("2026-11-04T03:00:00+00:00", late) == 0
        assert ap.regime_data_age_days("2026-11-03", NOW + timedelta(days=6)) == 6
        assert ap.regime_data_age_days(None, NOW) is None


class TestCliStaleness:
    def test_cli_stale_reading_through_the_real_explainer_vetoes(self, cli_env, monkeypatch, capsys):
        """settings on -> _live_regime_now -> regime_explainer.live_regime_now on a real
        DTO whose HMM was fitted on bars 10 days old: BUY vetoed regime_data_stale and
        the data date reaches preflight.json's limits."""
        from dto_models import MacroEconomicDTO
        from settings import settings
        import execution.regime_explainer as rex
        monkeypatch.setattr(settings, "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED", True, raising=False)
        monkeypatch.setattr(settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.8, raising=False)
        old = today_bar(10)
        dto = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.0, inflation_rate=2.5,
                               vix_value=16.0, sahm_rule_indicator=0.1, hmm_risk_on_probability=0.95,
                               hmm_data_as_of=old)
        monkeypatch.setattr(rex, "read_live_regime",
                            lambda: rex.LiveRegime(datetime.now(timezone.utc).isoformat(), dto, None))
        assert ap.main(_cli_setup(cli_env)) == 0
        out = json.loads(capsys.readouterr().out)
        (v,) = out["verdicts"]
        assert [r for r in v["reasons"] if r.startswith("regime_")] == [ap.REGIME_DATA_STALE]
        assert not v["passed"]
        assert out["limits"]["regime_data_as_of"] == old
        assert out["limits"]["regime_data_age_days"] == 10
