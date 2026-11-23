"""The 8000-byte entry-context budget keeps ``score_components``.

``pilots/paper_outcomes.py`` attributes realized pnl to each module's entry points
(``paper_entry_snapshots.key_indicators_json["score_components"]``), so the budget
must shorten free text and drop optional blocks BEFORE it touches score_components.
"""
from __future__ import annotations

import json

import pandas as pd

from execution import trade_context as tc

_COMPONENTS = {"macd_momentum": 4.5, "rsi_signal": -2.0, "edge_garch": 0.0, "trend": 7.25}


def _row(**over):
    row = {
        "Score": 70.0, "Action Signal": "BUY", "Macro Status": "RISK ON", "Forecast_30": 110.0,
        "Advisory_Action": "BUY", "Advisory_Conviction": 0.8,
        "Advisory_Rationale": "r" * 500,
        "Actionable Advice Signal": "a" * 2000,
        "Score_Components": dict(_COMPONENTS),
        "HMM_Regime_State": "risk_on",
    }
    row.update(over)
    return pd.Series(row)


def _ctx(monkeypatch, budget, row=None):
    monkeypatch.setattr(tc, "_ENTRY_JSON_BUDGET", budget)
    return tc.build_entry_context(
        _row() if row is None else row, sizing_source="kelly", effective_weight=0.05, equity=1e5, price=100.0,
    )


def test_text_is_trimmed_before_score_components_is_dropped(monkeypatch):
    full = json.loads(_ctx(monkeypatch, 10**6)["key_indicators_json"])
    assert full["score_components"] == _COMPONENTS
    total = len(json.dumps(full, sort_keys=True))
    # Squeeze by ~300 chars: only the rationale trim is needed to fit.
    ctx = _ctx(monkeypatch, total - 300)
    text = ctx["key_indicators_json"]
    assert len(text) <= total - 300
    ind = json.loads(text)
    assert ind["score_components"] == _COMPONENTS
    assert ind["context_status"] == "truncated"
    assert len(ind["advisory_rationale"]) < 500


def test_score_components_survives_dropping_other_optional_blocks(monkeypatch):
    full = json.loads(_ctx(monkeypatch, 10**6)["key_indicators_json"])
    without = dict(full, advisory_rationale=None, hmm_regime_state=None, macro_inputs=None,
                   signal_weight_multipliers_applied=None)
    budget = len(json.dumps(without, sort_keys=True)) + 40
    ind = json.loads(_ctx(monkeypatch, budget)["key_indicators_json"])
    assert ind["score_components"] == _COMPONENTS


def test_score_components_is_dropped_only_as_a_last_resort(monkeypatch):
    ind = json.loads(_ctx(monkeypatch, 300)["key_indicators_json"])
    assert ind["context_status"] == "truncated"
    assert ind.get("score_components") is None


def test_dumps_within_budget_drop_order_and_trim():
    payload = {"a": "x" * 1000, "b": {"k": 1}, "c": [1, 2, 3]}
    text = tc._dumps_within_budget(payload, 400, drop_order=("c", "b"), trim_text_keys=("a",))
    data = json.loads(text)
    assert len(text) <= 400
    assert data["b"] == {"k": 1}  # fits after the text trim; later keys untouched
    assert len(data["a"]) <= 400
