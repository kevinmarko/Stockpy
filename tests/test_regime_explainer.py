"""Tests for execution/regime_explainer.py (read-only regime report).

Plan: .claude/agent_tools_regime_explainer_and_preflight_check_implementation_plan.md.
Fully offline: the live read is replaced by a real ``MacroEconomicDTO`` built
from fixed inputs, so every verdict below comes from the production DTO and
risk-gate code, not from a stand-in.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from dto_models import MacroEconomicDTO
from execution import agentic_preflight as ap
from execution import regime_explainer as rex

AT = "2026-11-16T15:00:00+00:00"


def bar_date(days_ago=0):
    """A last-SPY-bar date *days_ago* before today (US/Eastern) -- the explainer
    and its preflight section measure data age against the wall clock."""
    return (datetime.now(ZoneInfo("America/New_York")).date() - timedelta(days=days_ago)).isoformat()


FRESH = object()


def dto(p=0.002, *, vix=18.0, sahm=0.1, curve=0.5, oas=3.0, unavailable=False, state="bear",
        data_as_of=FRESH):
    return MacroEconomicDTO(yield_curve_10y_2y=curve, high_yield_oas=oas, inflation_rate=2.5,
                            vix_value=vix, sahm_rule_indicator=sahm, hmm_risk_on_probability=p,
                            hmm_regime_state=state, data_unavailable=unavailable,
                            hmm_data_as_of=bar_date() if data_as_of is FRESH else data_as_of)


def live(d, error=None):
    return rex.LiveRegime(AT, d, error)


@pytest.fixture
def env(tmp_path, monkeypatch):
    from settings import settings
    import execution.kill_switch as ks
    monkeypatch.setattr(settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.80, raising=False)
    monkeypatch.setattr(settings, "HMM_RISK_ON_DOWNGRADE_THRESHOLD", 0.30, raising=False)
    monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    # These tests describe the block-mode gate; TestSizeDownMode covers the
    # default size_down mode (HMM_REGIME_GATE_MODE, 2026-11-23).
    monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "block", raising=False)
    monkeypatch.setattr(ks, "KILL_SWITCH_FILE", tmp_path / "KILL_SWITCH", raising=False)
    return tmp_path


class TestSizeDownMode:
    """HMM_REGIME_GATE_MODE=size_down: the report must say what the real gate,
    sizing module and preflight do -- buys allowed at the floored size."""

    @pytest.fixture
    def size_down(self, env, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "size_down", raising=False)
        monkeypatch.setattr(settings, "HMM_BEAR_MIN_SIZE_MULTIPLIER", 0.25, raising=False)
        return env

    def test_gate_section_says_allowed_at_reduced_size_and_agrees_with_gate(self, size_down):
        g = rex.explain(live=live(dto(0.002)), output_dir=size_down)["hmm"]["risk_gate"]
        assert g["buys_blocked"] is False
        assert "> block threshold 0.80" in g["arithmetic"]
        assert "size_down" in g["arithmetic"] and "floor 0.25" in g["arithmetic"]
        assert "BLOCKED" not in g["arithmetic"]
        # the real PreTradeRiskGate check agrees
        assert g["gate_verdict"]["passed"] is True
        assert g["gate_verdict"]["reason"].startswith("size-down mode")

    def test_below_threshold_wording_unchanged(self, size_down):
        g = rex.explain(live=live(dto(0.95)), output_dir=size_down)["hmm"]["risk_gate"]
        assert g["buys_blocked"] is False and "<= block threshold" in g["arithmetic"]

    def test_sizing_shows_the_floored_multiplier(self, size_down):
        s = rex.explain(live=live(dto(0.002)), output_dir=size_down)["sizing"]
        assert s["regime_multiplier"] == pytest.approx(0.25)
        assert "size-down floor" in s["explanation"]

    def test_unavailable_hmm_still_sizes_new_entries_at_zero(self, size_down):
        s = rex.explain(live=live(dto(None)), output_dir=size_down)["sizing"]
        assert s["regime_multiplier"] is None and s["new_entries_sized_at_zero"] is True


class TestHmmAndGate:
    def test_risk_off_blocked_arithmetic_shows_both_numbers(self, env):
        r = rex.explain(live=live(dto(0.002)), output_dir=env)
        h = r["hmm"]
        assert h["risk_on_probability"] == 0.002
        assert h["risk_off_probability"] == pytest.approx(0.998)
        assert h["as_of"] == AT and h["source"] == rex.LIVE_SOURCE
        g = h["risk_gate"]
        assert g["block_threshold"] == 0.80 and g["buys_blocked"] is True
        assert g["arithmetic"].startswith("risk-off 0.998 = 1 - risk-on 0.002 > block threshold 0.80")
        # the real PreTradeRiskGate check agrees
        assert g["gate_verdict"]["passed"] is False
        assert "risk-off=0.998" in g["gate_verdict"]["reason"]

    def test_risk_on_not_blocked(self, env):
        g = rex.explain(live=live(dto(0.95)), output_dir=env)["hmm"]["risk_gate"]
        assert g["buys_blocked"] is False and "<= block threshold" in g["arithmetic"]
        assert g["gate_verdict"]["passed"] is True

    def test_unavailable_hmm_is_null_not_zero_and_gate_skip_disclosed(self, env):
        r = rex.explain(live=live(dto(None)), output_dir=env)
        h = r["hmm"]
        assert h["risk_on_probability"] is None and h["risk_off_probability"] is None
        assert h["risk_gate"]["buys_blocked"] is None
        assert "SKIPS" in h["risk_gate"]["arithmetic"]
        assert h["risk_gate"]["gate_verdict"]["passed"] is True   # the gate's real behaviour
        # Since 2026-11 an unavailable HMM is an UNMEASURED multiplier (not a
        # neutral 1.0) and size_position() sizes new entries at 0.
        assert r["sizing"]["regime_multiplier"] is None
        assert r["sizing"]["multiplier_is_default"] is None
        assert r["sizing"]["new_entries_sized_at_zero"] is True
        text = rex.render_text(r)
        assert "(HMM unavailable: unmeasured, new entries sized at 0)" in text

    def test_read_failure_reports_error_and_nulls(self, env):
        r = rex.explain(live=live(None, error="RuntimeError: FRED down"), output_dir=env)
        assert r["hmm"]["read_error"] == "RuntimeError: FRED down"
        assert r["hmm"]["risk_on_probability"] is None
        assert r["hmm"]["risk_gate"]["gate_verdict"] is None
        assert r["sizing"]["regime_multiplier"] is None
        assert r["sizing"]["multiplier_is_default"] is None
        assert r["macro_kill_switch"]["macro_kill_switch_active"] is None
        assert r["agentic_preflight_regime_check"]["buy_vetoes_from_live_reading"] == [ap.REGIME_UNAVAILABLE]

    def test_reader_that_raises_is_contained(self, env):
        def boom():
            raise ValueError("nope")
        r = rex.explain(reader=boom, output_dir=env)
        assert "ValueError: nope" in r["hmm"]["read_error"]


class TestRegimeAndSizing:
    def test_hmm_downgrade_explained(self, env):
        reg = rex.explain(live=live(dto(0.1)), output_dir=env)["regime"]
        assert reg["rules_based_regime"] == "RISK ON" and reg["market_regime"] == "NEUTRAL"
        assert reg["hmm_downgrade_applied"] is True
        assert "downgraded to NEUTRAL" in reg["explanation"]

    def test_multiplier_is_hmm_probability_and_scope_is_stated(self, env):
        s = rex.explain(live=live(dto(0.4)), output_dir=env)["sizing"]
        assert s["regime_multiplier"] == pytest.approx(0.4)
        assert s["multiplier_is_default"] is False
        assert "suggested_position_pct" in s["not_applied_to"]

    def test_multiplier_disabled_module_still_applies_hmm_probability(self, env, monkeypatch):
        """Disabling regime_multiplier only drops its score weight in the aggregator;
        the registry still computes it and strategy_engine.py still sizes with its
        confidence, so the report must show the measured multiplier, not 1.0."""
        from settings import settings
        monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", ["regime_multiplier"], raising=False)
        r = rex.explain(live=live(dto(0.1)), output_dir=env)
        s = r["sizing"]
        assert s["regime_multiplier"] == pytest.approx(0.1) and s["module_disabled"] is True
        assert s["multiplier_is_default"] is False
        assert "still applies this multiplier" in s["explanation"]
        text = rex.render_text(r)
        assert "regime multiplier: 0.100 (module disabled for scoring only; sizing still applies it)" in text
        assert "neutral default" not in text

    def test_multiplier_matches_what_the_signal_pipeline_hands_strategy_engine(self, env, monkeypatch):
        """Parity with the real consumer: the registered module's own compute() --
        what registry.compute_all() puts in the outputs dict strategy_engine.py reads
        ``['regime_multiplier'].confidence`` from, disabled or not (the aggregator
        side is pinned by tests/test_vectorized_signal_parity.py)."""
        from types import SimpleNamespace

        import pandas as pd

        from settings import settings
        from signals.registry import global_registry
        monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", ["regime_multiplier"], raising=False)
        d = dto(0.1)
        engine_mult = global_registry.get("regime_multiplier").compute(
            pd.Series(dtype=float), SimpleNamespace(macro=d)).confidence
        s = rex.explain(live=live(d), output_dir=env)["sizing"]
        assert s["regime_multiplier"] == pytest.approx(engine_mult) == pytest.approx(0.1)

    def test_multiplier_disabled_and_hmm_unavailable_is_neutral_default(self, env, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", ["regime_multiplier"], raising=False)
        r = rex.explain(live=live(dto(None)), output_dir=env)
        assert r["sizing"]["regime_multiplier"] is None
        assert r["sizing"]["new_entries_sized_at_zero"] is True
        assert "(HMM unavailable: unmeasured, new entries sized at 0) (module disabled" in rex.render_text(r)


class TestMacroKillSwitch:
    def test_inputs_reported(self, env):
        k = rex.explain(live=live(dto(0.9, vix=35.0)), output_dir=env)["macro_kill_switch"]
        assert k["macro_kill_switch_active"] is True and k["macro_regime_gate_enabled"] is True
        assert k["inputs"] == {"vix": 35.0, "sahm_rule": 0.1, "yield_curve_10y_2y": 0.5, "high_yield_oas": 3.0}
        assert k["gate_verdict"]["passed"] is False
        assert k["global_kill_switch_active"] is False

    def test_data_unavailable_hides_substituted_inputs(self, env):
        r = rex.explain(live=live(dto(0.9, unavailable=True)), output_dir=env)
        k = r["macro_kill_switch"]
        assert k["macro_data_unavailable"] is True and k["macro_kill_switch_active"] is True
        assert set(k["inputs"].values()) == {None}
        assert r["regime"]["market_regime"] is None   # fail-closed RECESSION is not a measurement
        assert ap.REGIME_UNAVAILABLE not in r["agentic_preflight_regime_check"]["buy_vetoes_from_live_reading"]

    def test_gate_disabled_reported(self, env, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", False, raising=False)
        k = rex.explain(live=live(dto(0.9, vix=35.0)), output_dir=env)["macro_kill_switch"]
        assert k["macro_regime_gate_enabled"] is False and k["gate_verdict"]["passed"] is True


class TestFredInputsAsOf:
    """The observation date behind each FRED kill-switch input (2026-11-18)."""

    def test_reported_in_json_and_text(self, env):
        d = dto(0.9)
        d.macro_data_as_of = {"T10Y2Y": "2026-11-16", "UNRATE": "2026-10-01", "VIXCLS": None}
        r = rex.explain(live=live(d), output_dir=env)
        assert r["macro_kill_switch"]["inputs_as_of"] == {
            "T10Y2Y": "2026-11-16", "UNRATE": "2026-10-01", "VIXCLS": None}
        text = rex.render_text(r)
        assert "FRED data as of: T10Y2Y 2026-11-16, UNRATE 2026-10-01, VIXCLS " + rex.UNAVAILABLE in text

    def test_unknown_is_none_not_guessed(self, env):
        r = rex.explain(live=live(dto(0.9)), output_dir=env)
        assert r["macro_kill_switch"]["inputs_as_of"] is None
        assert "FRED data as of: " + rex.UNAVAILABLE in rex.render_text(r)

    def test_attribute_missing_on_dto_is_unavailable(self, env):
        class Bare:  # older object / test fake without macro_data_as_of
            pass
        assert rex._macro_inputs_as_of(Bare()) is None
        assert rex._macro_inputs_as_of(None) is None
        d = dto(0.9)
        del d.macro_data_as_of
        r = rex.explain(live=live(d), output_dir=env)
        assert r["macro_kill_switch"]["inputs_as_of"] is None
        assert "FRED data as of: " + rex.UNAVAILABLE in rex.render_text(r)

    def test_real_dto_constructor_is_the_single_normaliser(self, env):
        """The explainer passes through what MacroEconomicDTO normalised: a
        truthy non-str is str()-cast by the DTO (not dropped to None by the
        explainer), a falsy value is None, and the result is a copy."""
        import datetime as _dt
        d = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.0, inflation_rate=2.5,
                             vix_value=18.0, sahm_rule_indicator=0.1,
                             macro_data_as_of={"T10Y2Y": "2026-11-16", "UNRATE": _dt.date(2026, 10, 1),
                                               "VIXCLS": None})
        assert d.macro_data_as_of == {"T10Y2Y": "2026-11-16", "UNRATE": "2026-10-01", "VIXCLS": None}
        got = rex._macro_inputs_as_of(d)
        assert got == d.macro_data_as_of and got is not d.macro_data_as_of
        r = rex.explain(live=live(d), output_dir=env)
        assert r["macro_kill_switch"]["inputs_as_of"] == d.macro_data_as_of
        assert ("FRED data as of: T10Y2Y 2026-11-16, UNRATE 2026-10-01, VIXCLS " + rex.UNAVAILABLE
                in rex.render_text(r))


class TestPreflightSection:
    def test_off_by_default_and_live_vetoes(self, env):
        pf = rex.explain(live=live(dto(0.002)), output_dir=env)["agentic_preflight_regime_check"]
        assert pf["enabled"] is False
        assert pf["buy_vetoes_from_live_reading"] == [ap.REGIME_RISK_OFF]

    def test_live_regime_now_conversion(self):
        rn = rex.live_regime_now(live(dto(0.95, data_as_of="2026-11-13")))
        assert isinstance(rn, ap.RegimeNow)
        assert (rn.hmm_risk_on_probability, rn.market_regime, rn.as_of) == (0.95, "RISK ON", AT)
        assert rn.data_as_of == "2026-11-13"   # last SPY bar, not the wall clock
        failed = rex.live_regime_now(live(None, error="x"))
        assert (failed.hmm_risk_on_probability, failed.market_regime, failed.error) == (None, None, "x")


def _write_queue(out, *, gate_allowed=False):
    q = {"generated_at": "2026-11-16T17:34:02+00:00", "mode": "review", "max_notional_per_order": 50.0,
         "intents": [{"client_order_id": "c-WFC", "symbol": "WFC", "side": "buy", "action": "BUY",
                      "target_notional": 50.0, "conviction": 0.7, "gate_allowed": gate_allowed,
                      "gate_reasons": ([] if gate_allowed else
                                       ["hmm_regime: HMM risk-off=1.000 > block threshold 0.80"]),
                      "allow_place": False,
                      "context": {"regime": "RISK ON", "decision_price": 86.04,
                                  "sizing_binding_constraint": None}}]}
    (out / "execution_queue.json").write_text(json.dumps(q))
    return q


class TestSymbol:
    def test_blocked_intent_explained(self, env):
        _write_queue(env)
        (env / "state_snapshot.json").write_text(json.dumps({
            "timestamp": "2026-11-16T17:34:03+00:00", "market_regime": "NEUTRAL",
            "hmm_risk_on_probability": None, "signals": [
                {"symbol": "WFC", "action": "BUY", "regime_multiplier": 0.002,
                 "kelly_target_pre_regime": 0.05, "kelly_target_post_regime": 0.0001}]}))
        r = rex.explain(symbol="wfc", live=live(dto(0.002)), output_dir=env)
        s = r["symbol"]
        assert s["symbol"] == "WFC" and s["queue_available"] is True
        (it,) = s["intents"]
        assert it["gate_allowed"] is False and it["regime_at_decision"] == "RISK ON"
        text = " ".join(it["explanation"])
        assert "capped at max_notional_per_order $50.00" in text
        assert "regime multiplier is not part of this amount" in text
        assert "hmm_regime: HMM risk-off=1.000" in text
        # live NEUTRAL (HMM downgrade) vs decision RISK ON -> risk-off and flip
        assert it["regime_check_now"] == [ap.REGIME_RISK_OFF, ap.REGIME_FLIPPED_RISK_OFF]
        assert s["snapshot_sizing"]["regime_multiplier"] == 0.002
        assert any("post-regime 0.0001" in line for line in s["summary"])
        snap = r["last_cycle_snapshot"]
        assert snap["available"] is True and snap["hmm_risk_on_probability"] is None

    def test_preflight_verdict_included(self, env):
        q = _write_queue(env, gate_allowed=True)
        report = ap.preflight(q, ap.AccountState.from_mcp(None, None), {}, now=ap.datetime(
            2026, 11, 16, 17, 40, tzinfo=ap.timezone.utc), kill_switch_active=False, max_notional=50.0)
        ap.write_preflight(report, output_dir=env)
        it = rex.explain(symbol="WFC", live=live(dto(0.95)), output_dir=env)["symbol"]["intents"][0]
        assert it["preflight_verdict"]["passed"] is False
        assert ap.QUOTE_UNAVAILABLE in it["preflight_verdict"]["reasons"]
        assert any(line.startswith("Agentic preflight: vetoed") for line in it["explanation"])

    def test_symbol_not_queued(self, env):
        _write_queue(env)
        s = rex.explain(symbol="AAPL", live=live(dto(0.95)), output_dir=env)["symbol"]
        assert s["intents"] == [] and "no queued intent for AAPL" in s["summary"][0]

    def test_no_queue_no_snapshot(self, env):
        r = rex.explain(symbol="AAPL", live=live(dto(0.95)), output_dir=env)
        assert r["symbol"]["queue_available"] is False
        assert r["symbol"]["queue_status"] == "missing"
        assert r["symbol"]["summary"] == ["execution_queue.json missing"]
        assert r["last_cycle_snapshot"] == {"available": False, "status": "missing"}

    def test_corrupt_files_are_reported_as_unreadable_not_missing(self, env):
        (env / "execution_queue.json").write_text("{not json")
        (env / "state_snapshot.json").write_text("[1, 2")
        r = rex.explain(symbol="AAPL", live=live(dto(0.95)), output_dir=env)
        assert r["symbol"]["queue_status"].startswith("unreadable: JSONDecodeError")
        assert r["symbol"]["snapshot_status"].startswith("unreadable: JSONDecodeError")
        assert r["last_cycle_snapshot"]["status"].startswith("unreadable: JSONDecodeError")
        assert "unavailable (unreadable: JSONDecodeError" in rex.render_text(r)

    def test_non_object_queue_is_unreadable(self, env):
        (env / "execution_queue.json").write_text("[]")
        s = rex.explain(symbol="AAPL", live=live(dto(0.95)), output_dir=env)["symbol"]
        assert s["queue_status"] == "unreadable: top-level JSON is not an object"

    def test_preflight_status_missing_vs_corrupt(self, env):
        q = _write_queue(env)
        s = rex.explain(symbol="WFC", live=live(dto(0.95)), output_dir=env)["symbol"]
        assert s["preflight_status"] == "missing" and s["preflight_available"] is False
        folder = env / "agentic" / ap.run_id_for(ap.PreflightReport(q["generated_at"], "", "", [], [], {}))
        folder.mkdir(parents=True)
        (folder / ap.PREFLIGHT_FILENAME).write_text("{oops")
        s = rex.explain(symbol="WFC", live=live(dto(0.95)), output_dir=env)["symbol"]
        assert s["preflight_status"].startswith("unreadable: JSONDecodeError")
        # the public wrapper still returns None for both, unchanged
        assert ap.read_preflight_for_queue(q, output_dir=env) is None


class TestCliAndText:
    def test_json_round_trip(self, env, monkeypatch, capsys):
        monkeypatch.setattr(rex, "read_live_regime", lambda: live(dto(0.002)))
        assert rex.main(["--json", "--output-dir", str(env)]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["hmm"]["risk_off_probability"] == pytest.approx(0.998)
        assert "risk-on" in out["wording"]

    def test_text_render_states_both_numbers(self, env):
        text = rex.render_text(rex.explain(symbol="WFC", live=live(dto(0.002)), output_dir=env))
        assert "risk-on probability : 0.002" in text
        assert "risk-off probability: 0.998" in text
        assert "unavailable" in text   # no queue for WFC

    def test_text_render_unavailable(self, env):
        text = rex.render_text(rex.explain(live=live(None, error="x"), output_dir=env))
        assert "risk-on probability : unavailable" in text


class TestAdvisoryWording:
    """engine/advisory.py's verbose [A] line names the probability as risk-on."""

    @pytest.mark.parametrize("p,phrase", [(0.82, "strongly confirms risk-on (risk-on p=0.82)"),
                                          (0.50, "is uncertain (risk-on p=0.50)"),
                                          (0.00, "elevated risk-off pressure (risk-on p=0.00)")])
    def test_rationale_names_risk_on_probability(self, p, phrase, monkeypatch):
        import engine.advisory as adv
        from settings import settings
        monkeypatch.setattr(settings, "RATIONALE_VERBOSITY", "verbose", raising=False)
        text = adv._build_rationale(
            symbol="TEST", action="BUY", score=70, raw_signal="BUY", macro_regime="RISK ON",
            forecast_price=105.0, current_price=100.0, unrealized_pl_pct=0.0, dividend_yield=0.01,
            dividends_received=0.0, is_holding=False, holding_override_reason="", rsi=55.0,
            aroon_osc=60.0, garch_vol=0.18, hmm_risk_on_probability=p)
        assert phrase in text
        assert "(p=" not in text


class TestDataAsOf:
    """The reading is labelled with BOTH the wall clock (computed_at) and the
    trading date of the last SPY bar the HMM was fitted on (data_as_of)."""

    def test_fresh_reading_reports_both_times_and_no_warning(self, env):
        r = rex.explain(live=live(dto(0.95)), output_dir=env)
        h = r["hmm"]
        assert r["computed_at"] == AT and r["data_as_of"] == bar_date()
        assert h["computed_at"] == AT and h["as_of"] == AT
        assert h["data_as_of"] == bar_date() and h["data_age_days"] == 0
        assert h["data_stale"] is False and h["max_data_age_days"] == ap.REGIME_DATA_MAX_AGE_DAYS
        assert r["agentic_preflight_regime_check"]["buy_vetoes_from_live_reading"] == []
        assert "WARNING" not in rex.render_text(r)

    def test_stale_reading_is_flagged_and_vetoed(self, env):
        old = bar_date(ap.REGIME_DATA_MAX_AGE_DAYS + 3)
        r = rex.explain(live=live(dto(0.95, data_as_of=old)), output_dir=env)
        h = r["hmm"]
        assert h["data_as_of"] == old and h["data_age_days"] == ap.REGIME_DATA_MAX_AGE_DAYS + 3
        assert h["data_stale"] is True and "STALE" in h["freshness_note"]
        assert r["agentic_preflight_regime_check"]["buy_vetoes_from_live_reading"] == [ap.REGIME_DATA_STALE]
        text = rex.render_text(r)
        assert f"data as of          : {old}" in text
        assert "WARNING" in text and "STALE" in text and old in text

    def test_unknown_data_date_is_disclosed_and_vetoed(self, env):
        r = rex.explain(live=live(dto(0.95, data_as_of=None)), output_dir=env)
        h = r["hmm"]
        assert h["data_as_of"] is None and h["data_age_days"] is None and h["data_stale"] is None
        assert r["agentic_preflight_regime_check"]["buy_vetoes_from_live_reading"] == [
            ap.REGIME_DATA_AGE_UNKNOWN]
        text = rex.render_text(r)
        assert "data as of          : unavailable" in text and "UNKNOWN" in text

    def test_failed_read_has_no_data_date(self, env):
        r = rex.explain(live=live(None, error="x"), output_dir=env)
        assert r["data_as_of"] is None and r["hmm"]["data_as_of"] is None
        assert "WARNING" not in rex.render_text(r)


class TestReadOnly:
    """``read_live_regime`` (the explainer and the preflight's live read) never
    writes the shared DB and never refits the process-wide warm HMM."""

    WRITERS = ("_upsert_bars", "_upsert_macro", "_upsert_fundamentals", "upsert_fundamentals_pit",
               "upsert_analyst_snapshot", "upsert_earnings_events", "upsert_insider_stats",
               "upsert_sector_snapshots")

    @pytest.fixture
    def wired(self, monkeypatch):
        """A real MacroEngine + HistoricalStore path behind build_macro_dto, with
        offline stand-ins for FRED and the bars provider, and every HistoricalStore
        write method replaced by a recorder."""
        import numpy as np
        import pandas as pd

        import data.historical_store as hs
        import data_engine
        import pipeline.advisory_inputs as ai
        from settings import settings

        writes = []
        for name in self.WRITERS:
            if hasattr(hs.HistoricalStore, name):
                monkeypatch.setattr(hs.HistoricalStore, name,
                                    lambda self, *a, _n=name, **k: writes.append(_n) or 0)
        idx = pd.bdate_range(end=pd.Timestamp(bar_date()), periods=320)
        rng = np.random.default_rng(7)
        close = 400.0 * np.exp(np.cumsum(rng.normal(0, 0.01, len(idx))))
        spy = pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99,
                            "Close": close, "Volume": 1e6}, index=idx)
        macro = pd.DataFrame({"VIXCLS": 15 + rng.normal(0, 2, len(idx)),
                              "T10Y2Y": 0.3 + rng.normal(0, 0.1, len(idx)),
                              "BAMLH0A0HYM2": 3.5 + rng.normal(0, 0.2, len(idx)),
                              "T10YIE": 2.2 + rng.normal(0, 0.05, len(idx))}, index=idx)

        class FakeDE:
            fred = None  # Sahm falls back -> data_unavailable; the HMM still runs
            last_macro_raw_fabricated_keys = frozenset()

            def __init__(self, *_a, **_k):
                pass

            def fetch_macro_raw(self):
                return {"T10Y2Y": 0.3, "BAMLH0A0HYM2": 3.5, "UNRATE": 4.0, "VIXCLS": 15.0}

            def fetch_macro_history(self, *_a, **_k):
                return macro.copy()

            def fetch_technical_raw(self, tickers, *_a, **_k):
                return {t: spy.copy() for t in tickers}

        class FakeProvider:
            source_name = "test"

            def get_intraday_bars(self, symbol, lookback_days=504):
                return spy.copy()

        monkeypatch.setattr(data_engine, "DataEngine", FakeDE)
        monkeypatch.setattr(ai, "get_provider", lambda: FakeProvider())
        monkeypatch.setattr(settings, "FRED_API_KEY", "dummy-readonly-test", raising=False)
        monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", True, raising=False)
        ai.reset_macro_engine_cache()
        yield ai, writes
        ai.reset_macro_engine_cache()

    def test_read_live_regime_performs_no_db_writes_and_keeps_warm_hmm(self, wired):
        ai, writes = wired
        live_reading = rex.read_live_regime()
        assert live_reading.error is None and live_reading.dto is not None
        assert writes == []
        # The fixture's SPY bars are business days ending on or before today, so on a
        # weekend the last bar is Friday, not today.
        import pandas as pd
        last_bar = pd.bdate_range(end=pd.Timestamp(bar_date()), periods=1)[-1]
        assert live_reading.data_as_of == last_bar.date().isoformat()
        assert live_reading.dto.hmm_risk_on_probability is not None   # the HMM really ran
        # the cached process-wide detector was not fitted (the read fit a copy)
        assert ai.get_macro_engine("dummy-readonly-test")._hmm_detector.model is None

    def test_default_build_still_persists(self, wired):
        """Control: the daemon's default (persist=True) path still writes, so the
        recorder above is really watching the writes the explainer avoids."""
        ai, writes = wired
        ai.build_macro_dto()
        assert writes, "persist=True must still top up the store"
