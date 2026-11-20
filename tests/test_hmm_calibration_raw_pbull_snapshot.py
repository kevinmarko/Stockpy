"""
tests/test_hmm_calibration_raw_pbull_snapshot.py
================================================
Follow-up to the calibrated HMM regime measure (PR #1227,
``HMM_REGIME_CALIBRATION_ENABLED``): with the flag on,
``MacroEconomicDTO.hmm_risk_on_probability`` (and so the snapshot's
``hmm_risk_on_probability``) is the calibrated value. This file pins that

* flag on: the raw P(bull) travels beside it as
  ``hmm_raw_risk_on_probability`` (DTO and ``state_snapshot.json``), None when
  there was no reading -- never 0.0 -- and ``hmm_data_as_of`` is the
  calibrated session date (``calibrated_as_of``), not the SPY last bar;
* flag off: no new DTO values, no new snapshot keys (output unchanged).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import main_orchestrator as mo
from dto_models import MacroEconomicDTO
from macro_engine import MacroEngine, hmm_calibration_dto_kwargs
from settings import settings

#: What MacroEngine._apply_hmm_calibration returns (flag-on shape).
CALIBRATED_RESULT = {
    "risk_on_probability": 0.62,
    "regime_state_label": "Bull",
    "raw_risk_on_probability": 0.04,
    "raw_regime_state_label": "Bear",
    "raw_computed_on_dropped_frame": True,
    "calibrated_as_of": "2026-11-18",
    "calibration": {"as_of": "2026-11-18"},
}
#: What compute_hmm_risk_on_probability returns with the flag off.
RAW_RESULT = {"risk_on_probability": 0.04, "regime_state_label": "Bear"}


def _strict_json(path):
    def _reject(token):
        raise ValueError(f"non-standard JSON constant {token!r}")
    return json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject)


# ── helper ────────────────────────────────────────────────────────────────


class TestHmmCalibrationDtoKwargs:
    def test_flag_off_adds_nothing(self):
        assert hmm_calibration_dto_kwargs(RAW_RESULT, calibration_enabled=False) == {}
        assert hmm_calibration_dto_kwargs(CALIBRATED_RESULT, calibration_enabled=False) == {}
        assert hmm_calibration_dto_kwargs(None, calibration_enabled=False) == {}

    def test_flag_on_carries_raw_and_calibrated_date(self):
        assert hmm_calibration_dto_kwargs(CALIBRATED_RESULT, calibration_enabled=True) == {
            "hmm_calibration_enabled": True,
            "hmm_raw_risk_on_probability": 0.04,
            "hmm_data_as_of": "2026-11-18",
        }

    def test_flag_on_without_a_reading_is_none_not_zero(self):
        out = hmm_calibration_dto_kwargs(None, calibration_enabled=True)
        assert out == {"hmm_calibration_enabled": True,
                       "hmm_raw_risk_on_probability": None, "hmm_data_as_of": None}

    def test_genuine_zero_raw_is_kept(self):
        res = dict(CALIBRATED_RESULT, raw_risk_on_probability=0.0)
        assert hmm_calibration_dto_kwargs(res, calibration_enabled=True)[
            "hmm_raw_risk_on_probability"] == 0.0

    def test_failed_calibration_keeps_raw_and_unknown_date(self):
        res = dict(CALIBRATED_RESULT, risk_on_probability=None, calibrated_as_of=None)
        out = hmm_calibration_dto_kwargs(res, calibration_enabled=True)
        assert out["hmm_raw_risk_on_probability"] == 0.04
        assert out["hmm_data_as_of"] is None


class TestDtoFields:
    def test_defaults_are_off_and_none(self):
        dto = MacroEconomicDTO(yield_curve_10y_2y=0.4, high_yield_oas=3.0, inflation_rate=2.5)
        assert dto.hmm_calibration_enabled is False
        assert dto.hmm_raw_risk_on_probability is None

    def test_raw_value_does_not_feed_the_regime(self):
        """Reporting-only: a raw 0.0 next to a calibrated 0.9 changes nothing."""
        base = dict(yield_curve_10y_2y=0.4, high_yield_oas=3.0, inflation_rate=2.5,
                    vix_value=14.0, sahm_rule_indicator=0.1, hmm_risk_on_probability=0.9)
        a = MacroEconomicDTO(**base)
        b = MacroEconomicDTO(**base, hmm_raw_risk_on_probability=0.0,
                             hmm_calibration_enabled=True)
        assert b.hmm_raw_risk_on_probability == 0.0
        assert (a.market_regime, a.killSwitch) == (b.market_regime, b.killSwitch)


# ── daemon path: MacroStep → StateSnapshotStep → writer ───────────────────


def _macro_step_ctx(me):
    from main_orchestrator import EngineContext
    from pipeline.context import RunContext

    ctx = RunContext(
        force_account=False, started_at=datetime.now(timezone.utc),
        watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda *a, **k: None, build_universe_fn=lambda *a, **k: [],
        build_macro_dto_fn=lambda: None, get_provider_fn=lambda: None,
        fetch_bars_fn=lambda *a, **k: {}, build_context_extras_fn=lambda *a, **k: {},
        advisory_evaluate_fn=lambda *a, **k: None,
        symbols=[], market=None, tech_raw={},
        macro_raw={"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0, "VIXCLS": 16.0},
        engine_context=EngineContext(macro_engine=me),
    )
    ctx.context_extras["macro_raw_fabricated_keys"] = frozenset()
    return ctx


class TestMacroStep:
    def _run(self, monkeypatch, flag, result):
        from data_engine import MockDataEngine
        from pipeline.production_steps import MacroStep

        monkeypatch.setattr(settings, "HMM_REGIME_CALIBRATION_ENABLED", flag)
        me = MacroEngine(data_engine=MockDataEngine())
        me._calculate_sahm_rule_detailed = lambda: (0.1, False)
        me.compute_hmm_risk_on_probability = lambda spy, persist=True: result
        ctx = _macro_step_ctx(me)
        MacroStep().run(ctx)
        return ctx.macro_dto

    def test_flag_off_dto_unchanged(self, monkeypatch):
        dto = self._run(monkeypatch, False, RAW_RESULT)
        assert dto.hmm_risk_on_probability == pytest.approx(0.04)
        assert dto.hmm_calibration_enabled is False
        assert dto.hmm_raw_risk_on_probability is None
        assert dto.hmm_data_as_of is None  # MacroStep never set it before

    def test_flag_on_carries_raw_and_calibrated_date(self, monkeypatch):
        dto = self._run(monkeypatch, True, CALIBRATED_RESULT)
        assert dto.hmm_risk_on_probability == pytest.approx(0.62)
        assert dto.hmm_calibration_enabled is True
        assert dto.hmm_raw_risk_on_probability == pytest.approx(0.04)
        assert dto.hmm_data_as_of == "2026-11-18"

    def test_flag_on_unavailable_is_none(self, monkeypatch):
        dto = self._run(monkeypatch, True, None)
        assert dto.hmm_risk_on_probability is None
        assert dto.hmm_raw_risk_on_probability is None
        assert dto.hmm_data_as_of is None


class TestStateSnapshotStep:
    def _run(self, monkeypatch, tmp_path, macro_dto):
        import main_orchestrator
        from pipeline.context import RunContext
        from pipeline.production_steps import StateSnapshotStep

        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path, raising=False)
        seen: dict = {}
        monkeypatch.setattr(main_orchestrator, "_write_state_snapshot",
                            lambda *a, **kw: seen.update(kw))
        monkeypatch.setattr(main_orchestrator, "generate_html_report", lambda *a, **kw: None)
        ctx = RunContext(
            force_account=False, started_at=datetime.now(), watchlist_file="watchlist.txt",
            fetch_account_snapshot_fn=lambda *a, **k: None, build_universe_fn=lambda *a, **k: [],
            build_macro_dto_fn=lambda *a, **k: None, get_provider_fn=lambda *a, **k: None,
            fetch_bars_fn=lambda *a, **k: {}, build_context_extras_fn=lambda *a, **k: {},
            advisory_evaluate_fn=lambda *a, **k: None,
        )
        ctx.market = SimpleNamespace()
        ctx.symbols = []
        ctx.macro_raw = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.5, "UNRATE": 3.8, "VIXCLS": 15.0}
        ctx.macro_dto = macro_dto
        ctx.dashboard_df = pd.DataFrame()
        StateSnapshotStep().run(ctx)
        return seen

    @staticmethod
    def _dto(**kw):
        base = dict(yield_curve_10y_2y=0.4, high_yield_oas=3.0, inflation_rate=2.5,
                    vix_value=17.0, sahm_rule_indicator=0.12, hmm_risk_on_probability=0.62)
        base.update(kw)
        return MacroEconomicDTO(**base)

    def test_flag_off_passes_no_new_kwargs(self, monkeypatch, tmp_path):
        seen = self._run(monkeypatch, tmp_path, self._dto())
        for key in ("hmm_calibration_enabled", "hmm_raw_risk_on_probability", "hmm_data_as_of"):
            assert key not in seen

    def test_no_dto_passes_no_new_kwargs(self, monkeypatch, tmp_path):
        seen = self._run(monkeypatch, tmp_path, None)
        assert "hmm_calibration_enabled" not in seen

    def test_flag_on_passes_raw_and_date(self, monkeypatch, tmp_path):
        dto = self._dto(hmm_calibration_enabled=True, hmm_raw_risk_on_probability=0.04,
                        hmm_data_as_of="2026-11-18")
        seen = self._run(monkeypatch, tmp_path, dto)
        assert seen["hmm_risk_on_probability"] == pytest.approx(0.62)
        assert seen["hmm_calibration_enabled"] is True
        assert seen["hmm_raw_risk_on_probability"] == pytest.approx(0.04)
        assert seen["hmm_data_as_of"] == "2026-11-18"


class TestSnapshotWriter:
    def _snap(self, tmp_path, monkeypatch, **kwargs):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        final_df = pd.DataFrame([{"Symbol": "AAPL", "Action Signal": "BUY"}])
        mo._write_state_snapshot({"VIXCLS": 17.5}, final_df, ["AAPL"],
                                 hmm_risk_on_probability=0.62, **kwargs)
        return _strict_json(tmp_path / "state_snapshot.json")

    def test_flag_off_snapshot_has_no_new_keys(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch)
        assert "hmm_raw_risk_on_probability" not in snap
        assert "hmm_data_as_of" not in snap
        # Values handed in without the flag are ignored, not published.
        snap = self._snap(tmp_path, monkeypatch, hmm_raw_risk_on_probability=0.04,
                          hmm_data_as_of="2026-11-18")
        assert "hmm_raw_risk_on_probability" not in snap

    def test_flag_off_snapshot_is_byte_identical(self, tmp_path, monkeypatch):
        """Flag off (default or explicit False, even with raw values handed in)
        -> identical snapshot content (the write timestamp aside)."""
        a = self._snap(tmp_path, monkeypatch)
        b = self._snap(tmp_path, monkeypatch, hmm_calibration_enabled=False,
                       hmm_raw_risk_on_probability=0.04, hmm_data_as_of="2026-11-18")
        for snap in (a, b):
            snap.pop("timestamp")
        assert a == b

    def test_flag_on_publishes_both_readings(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch, hmm_calibration_enabled=True,
                          hmm_raw_risk_on_probability=0.04, hmm_data_as_of="2026-11-18")
        assert snap["hmm_risk_on_probability"] == pytest.approx(0.62)
        assert snap["hmm_raw_risk_on_probability"] == pytest.approx(0.04)
        assert snap["hmm_data_as_of"] == "2026-11-18"

    def test_flag_on_unavailable_is_null_not_zero(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch, hmm_calibration_enabled=True,
                          hmm_raw_risk_on_probability=None, hmm_data_as_of=None)
        assert snap["hmm_raw_risk_on_probability"] is None
        assert snap["hmm_data_as_of"] is None

    def test_flag_on_genuine_zero_and_nan(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch, hmm_calibration_enabled=True,
                          hmm_raw_risk_on_probability=0.0)
        assert snap["hmm_raw_risk_on_probability"] == 0.0
        snap = self._snap(tmp_path, monkeypatch, hmm_calibration_enabled=True,
                          hmm_raw_risk_on_probability=float("nan"))
        assert snap["hmm_raw_risk_on_probability"] is None


# ── read path: pipeline/advisory_inputs.py::build_macro_dto ───────────────


class TestBuildMacroDto:
    def setup_method(self):
        import pipeline.advisory_inputs as ai
        ai.reset_macro_engine_cache()

    def teardown_method(self):
        import pipeline.advisory_inputs as ai
        ai.reset_macro_engine_cache()

    def _run(self, monkeypatch, flag, result):
        import pipeline.advisory_inputs as ai

        monkeypatch.setattr(ai.settings, "FRED_API_KEY", "dummy_key_for_test")
        monkeypatch.setattr(ai.settings, "HISTORICAL_STORE_ENABLED", True, raising=False)
        monkeypatch.setattr(ai.settings, "HMM_REGIME_CALIBRATION_ENABLED", flag)
        spy = pd.DataFrame({"Close": [1.0, 2.0]},
                           index=pd.to_datetime(["2026-11-18", "2026-11-19"]))
        with patch("data_engine.DataEngine") as MockDE, \
             patch("macro_engine.MacroEngine") as MockME, \
             patch("data.historical_store.HistoricalStore") as MockHS, \
             patch("pipeline.advisory_inputs.get_provider"):
            fake_de = MagicMock()
            fake_de.fetch_macro_raw.return_value = {}
            MockDE.return_value = fake_de
            fake_me = MagicMock()
            fake_me.data_engine = fake_de
            fake_me.compute_hmm_risk_on_probability.return_value = result
            fake_me._calculate_sahm_rule_detailed.return_value = (0.0, False)
            MockME.return_value = fake_me
            MockHS.return_value.get_bars.return_value = spy
            return ai.build_macro_dto(persist=False)

    def test_flag_off_dates_by_spy_last_bar(self, monkeypatch):
        dto = self._run(monkeypatch, False, RAW_RESULT)
        assert dto.hmm_data_as_of == "2026-11-19"
        assert dto.hmm_calibration_enabled is False
        assert dto.hmm_raw_risk_on_probability is None

    def test_flag_on_dates_by_calibrated_session(self, monkeypatch):
        dto = self._run(monkeypatch, True, CALIBRATED_RESULT)
        assert dto.hmm_risk_on_probability == pytest.approx(0.62)
        assert dto.hmm_raw_risk_on_probability == pytest.approx(0.04)
        assert dto.hmm_data_as_of == "2026-11-18"
        assert dto.hmm_calibration_enabled is True

    def test_flag_on_no_reading_is_unknown(self, monkeypatch):
        dto = self._run(monkeypatch, True, None)
        assert dto.hmm_risk_on_probability is None
        assert dto.hmm_raw_risk_on_probability is None
        assert dto.hmm_data_as_of is None
