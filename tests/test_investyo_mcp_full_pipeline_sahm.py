"""trigger_full_pipeline step 3: a fallback Sahm must never print as a reading
and must make the kill switch fail closed (CONSTRAINT #4/#6)."""

import pandas as pd

import investyo_mcp_server as srv
from macro_engine import MacroEngine


class _SnapshotStub:
    def __init__(self, values, fabricated_keys=frozenset()):
        self.values = values
        self.fabricated_keys = fabricated_keys


class _DEStub:
    def __init__(self, values, fabricated_keys=frozenset()):
        self._snap = _SnapshotStub(values, fabricated_keys)

    def fetch_macro_raw_snapshot(self):
        return self._snap


class _EngineStub:
    """Real kill-switch logic, stubbed Sahm."""

    def __init__(self, sahm_val, used_fallback):
        self._sahm = (sahm_val, used_fallback)
        self.killswitch_calls = []
        self._real = MacroEngine.__new__(MacroEngine)

    def _calculate_sahm_rule_detailed(self):
        return self._sahm

    def run_macro_killswitch(
        self, macro_raw, sahm_val, *, fabricated_keys=frozenset(), sahm_used_fallback=False
    ):
        self.killswitch_calls.append((sahm_val, fabricated_keys))
        return MacroEngine.run_macro_killswitch(
            self._real, macro_raw, sahm_val, fabricated_keys=fabricated_keys,
            sahm_used_fallback=sahm_used_fallback,
        )


_GOOD = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0, "VIXCLS": 16.0}


def test_measured_sahm_reports_number_and_ok():
    eng = _EngineStub(0.1, False)
    line = srv._full_pipeline_macro_step(_DEStub(dict(_GOOD)), eng)
    assert "Sahm=0.1" in line
    assert "regime=RISK ON" in line
    assert line.startswith("✅")


def test_fallback_sahm_reports_unavailable_and_fails_closed():
    eng = _EngineStub(0.0, True)
    line = srv._full_pipeline_macro_step(_DEStub(dict(_GOOD)), eng)
    assert "Sahm=unavailable" in line
    assert "Sahm=0.0" not in line
    assert "regime=RECESSION" in line
    assert not line.startswith("✅")
    assert "DEGRADED" in line


def test_fabricated_keys_reach_killswitch_and_degrade():
    eng = _EngineStub(0.1, False)
    fab = frozenset({"T10Y2Y", "BAMLH0A0HYM2", "VIXCLS"})
    line = srv._full_pipeline_macro_step(_DEStub(dict(_GOOD), fab), eng)
    assert eng.killswitch_calls[0][1] == fab
    assert "regime=RECESSION" in line
    assert "VIX=unavailable" in line
    assert "DEGRADED" in line


def test_vix_only_fabricated_is_degraded_and_recession_never_risk_on():
    eng = _EngineStub(0.1, False)
    line = srv._full_pipeline_macro_step(
        _DEStub(dict(_GOOD), frozenset({"VIXCLS"})), eng
    )
    assert "DEGRADED" in line
    assert "regime=RECESSION" in line
    assert "RISK ON" not in line
    assert "VIX=unavailable" in line


def test_full_pipeline_tool_surfaces_degraded_sahm(monkeypatch):
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import data.historical_store as hs_mod
    import data_engine as de_mod
    import macro_engine as me_mod

    idx = pd.bdate_range("2024-01-01", periods=3)
    bars = pd.DataFrame(
        {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 100}, index=idx
    )
    store = MagicMock()
    store.get_bars.return_value = bars
    monkeypatch.setattr(hs_mod, "HistoricalStore", lambda *a, **k: store)
    monkeypatch.setattr(de_mod, "DataEngine", lambda *a, **k: _DEStub(dict(_GOOD)), raising=False)
    monkeypatch.setattr(me_mod, "MacroEngine", lambda *a, **k: _EngineStub(0.0, True))
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **k: SimpleNamespace(stdout="", stderr="", returncode=0)
    )
    out = srv.trigger_full_pipeline("AAPL")
    assert "Sahm=unavailable" in out
    assert "Sahm=0.0" not in out
