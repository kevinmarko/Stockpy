"""PAPER_PIPELINE_SKIP_REGIME_GATES: main_pipeline's paper orders skip the
regime vetoes (macro kill switch, HMM risk-off) while the advisory path and the
Robinhood queue keep both.

Covers:
  * the setting ships on, is a DANGEROUS_KEYS member and GUI-writable;
  * ``_paper_regime_skip`` / ``_paper_action_signal`` / ``_probe_weight_for_row``;
  * ``_execute_broker_orders`` against the REAL ``PreTradeRiskGate.run_all``
    regime checks: a kill-switch-held BUY and an HMM-blocked BUY trade on paper
    with the skip on, never with it off, and never when the macro data is
    unavailable (missing-data fail-closed is not a regime veto);
  * the probe stays sized by the row's regime multiplier with the skip on
    (operator 2026-11-23: #1325's bear size-down governs paper sizing);
  * entry snapshots are tagged ``regime_gates_skipped``;
  * ``final_df`` (what the advisory path, the snapshot and the Robinhood queue
    read) is never mutated, the queue builder's output does not depend on the
    setting, and none of the advisory/queue modules read the new names;
  * the entry-rule "off" values (daily cap 0 = unlimited, blackout 0 = off,
    run-up 0 = off) the coordinator sets after merge are accepted and mean off.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import List

import pandas as pd
import pytest

import main_orchestrator
from dto_models import MacroEconomicDTO
from execution.risk_gate import ALL_CHECK_NAMES
from execution.risk_gate import PreTradeRiskGate as _RealPreTradeRiskGate
from tests.test_execute_broker_orders import (
    MockBroker,
    _install_fmp_paper_stack,
    _make_ts_store,
    _probe_df,
    _probe_on,
)

_REGIME_CHECKS = frozenset({"hmm_regime", "macro_kill_switch"})
_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _skip(monkeypatch, on: bool) -> None:
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_SKIP_REGIME_GATES", on, raising=False)


def _macro(*, vix: float = 15.0, hmm_on: float = 0.9, unavailable: bool = False) -> MacroEconomicDTO:
    return MacroEconomicDTO(
        yield_curve_10y_2y=0.42, high_yield_oas=3.1, inflation_rate=2.5,
        sahm_rule_indicator=0.13, vix_value=vix, hmm_risk_on_probability=hmm_on,
        data_unavailable=unavailable,
    )


class _RealRegimeChecksGate:
    """The real ``PreTradeRiskGate.run_all`` restricted to the two regime checks
    (every other check is market-hours/ledger plumbing exercised elsewhere).
    Records the ``skip`` set OrderManager passed."""

    def __init__(self):
        self._gate = _RealPreTradeRiskGate()
        self.skips: List[frozenset] = []
        self.results = []

    def run_all(self, intent, context, *, skip=()):
        self.skips.append(frozenset(skip))
        passed, results = self._gate.run_all(
            intent, context, skip=frozenset(skip) | (ALL_CHECK_NAMES - _REGIME_CHECKS),
        )
        self.results.append(results)
        return passed, results


def _run(monkeypatch, df, *, macro, skip_on: bool, tmp_path):
    import execution.risk_gate as risk_mod

    monkeypatch.setattr(main_orchestrator.settings, "OUTPUT_DIR", tmp_path, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "MACRO_REGIME_GATE_ENABLED", True, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.7, raising=False)
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    gate = _RealRegimeChecksGate()
    monkeypatch.setattr(risk_mod, "PreTradeRiskGate", lambda *a, **k: gate)
    _skip(monkeypatch, skip_on)
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False, macro_dto=macro))
    return broker, gate


def _held_buy_df(**over):
    row = {"Symbol": "AGNC", "Action Signal": "HOLD", "Action_Signal_Pre_Macro": "BUY",
           "Kelly Target": 0.02, "Price": 10.0}
    row.update(over)
    return _probe_df([row])


# ---------------------------------------------------------------------------
# setting plumbing
# ---------------------------------------------------------------------------

def test_setting_ships_on_and_is_dangerous_and_writable():
    from settings import Settings
    from settings_keysets import DANGEROUS_KEYS
    from shared.env_io import ALLOWED_KEYS

    assert Settings.model_fields["PAPER_PIPELINE_SKIP_REGIME_GATES"].default is True
    assert "PAPER_PIPELINE_SKIP_REGIME_GATES" in DANGEROUS_KEYS
    assert "PAPER_PIPELINE_SKIP_REGIME_GATES" in ALLOWED_KEYS


def test_paper_regime_skip_sets(monkeypatch):
    from execution.forward_test_sleeves import SLEEVE_SKIPPED_RISK_CHECKS

    _skip(monkeypatch, False)
    assert main_orchestrator._paper_regime_skip(_macro()) == (False, frozenset())
    _skip(monkeypatch, True)
    on, skip = main_orchestrator._paper_regime_skip(_macro())
    assert on is True and skip == _REGIME_CHECKS == SLEEVE_SKIPPED_RISK_CHECKS
    # Missing macro data is a fail-closed block, not a regime veto: it stays.
    assert main_orchestrator._paper_regime_skip(_macro(unavailable=True)) == (True, frozenset({"hmm_regime"}))
    # No macro DTO at all: nothing for either check to read; both skipped.
    assert main_orchestrator._paper_regime_skip(None) == (True, _REGIME_CHECKS)


@pytest.mark.parametrize("action,pre,use,expected", [
    ("HOLD", "BUY", True, "BUY"),
    ("HOLD", "STRONG BUY", True, "STRONG BUY"),
    ("HOLD", "BUY", False, "HOLD"),
    ("HOLD", "AVOID (HEAT LIMIT)", True, "HOLD"),   # heat halt reaches the pre-macro column
    ("HOLD", "HOLD", True, "HOLD"),
    ("HOLD", "", True, "HOLD"),                      # column absent / blank-filled
    ("RISK REDUCE", "RISK REDUCE", True, "RISK REDUCE"),
    ("BUY", "BUY", True, "BUY"),
])
def test_paper_action_signal(action, pre, use, expected):
    row = {"Action Signal": action, "Action_Signal_Pre_Macro": pre}
    assert main_orchestrator._paper_action_signal(row, use) == expected


def test_probe_honors_bear_size_down_floor(monkeypatch):
    # #1325 size-down governs: a deep-bear HMM reading sizes the probe at the
    # HMM_BEAR_MIN_SIZE_MULTIPLIER floor, never at full weight.
    from signals.regime_multiplier import bear_sizing_multiplier
    monkeypatch.setattr(main_orchestrator.settings, "HMM_REGIME_GATE_MODE", "size_down", raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "HMM_BEAR_MIN_SIZE_MULTIPLIER", 0.25, raising=False)
    row = {"Regime_Multiplier": bear_sizing_multiplier(0.0145), "Meta_Label_Composite": 1.0,
           "GARCH_Vol": 0.25, "DualMomentum_Signal": "disabled"}
    w, why = main_orchestrator._probe_weight_for_row(row, 0.01)
    assert why is None and w == pytest.approx(0.0025)


@pytest.mark.parametrize("regime", [0.0, float("nan"), None])
def test_probe_withheld_on_unmeasured_or_zero_regime(regime):
    row = {"Regime_Multiplier": regime, "Meta_Label_Composite": 1.0, "GARCH_Vol": 0.25,
           "DualMomentum_Signal": "disabled"}
    assert main_orchestrator._probe_weight_for_row(row, 0.01) == (0.0, "regime_multiplier_not_positive")


@pytest.mark.parametrize("col,val,reason", [
    ("GARCH_Vol", float("nan"), "vol_unmeasured"),
    ("Meta_Label_Composite", 0.0, "meta_label_not_positive"),
])
def test_probe_keeps_non_regime_withholds(col, val, reason):
    row = {"Regime_Multiplier": 1.0, "Meta_Label_Composite": 1.0, "GARCH_Vol": 0.25,
           "DualMomentum_Signal": "disabled", col: val}
    assert main_orchestrator._probe_weight_for_row(row, 0.01) == (0.0, reason)


def test_probe_still_regime_scaled_when_not_skipped():
    row = {"Regime_Multiplier": 0.5, "Meta_Label_Composite": 1.0, "GARCH_Vol": 0.25,
           "DualMomentum_Signal": "disabled"}
    assert main_orchestrator._probe_weight_for_row(row, 0.01) == (pytest.approx(0.005), None)
    row["Regime_Multiplier"] = 0.0
    assert main_orchestrator._probe_weight_for_row(row, 0.01)[1] == "regime_multiplier_not_positive"


# ---------------------------------------------------------------------------
# _execute_broker_orders against the real regime checks
# ---------------------------------------------------------------------------

def test_kill_switch_held_buy_trades_on_paper_only_with_skip_on(monkeypatch, tmp_path):
    macro = _macro(vix=35.0)  # killSwitch True (VIX > 30)
    assert macro.killSwitch is True
    broker, gate = _run(monkeypatch, _held_buy_df(), macro=macro, skip_on=True, tmp_path=tmp_path)
    assert [(o.symbol, o.qty) for o in broker.submitted] == [("AGNC", pytest.approx(200.0))]
    assert gate.skips == [_REGIME_CHECKS]

    broker, gate = _run(monkeypatch, _held_buy_df(), macro=macro, skip_on=False, tmp_path=tmp_path)
    assert broker.submitted == []  # HOLD stays HOLD; nothing reaches the gate
    assert gate.skips == []


def test_real_macro_check_blocks_a_buy_with_skip_off_not_on(monkeypatch, tmp_path):
    macro = _macro(vix=35.0)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Kelly Target": 0.02, "Price": 10.0}])
    # block mode: in size_down the paper regime veto withholds it before the
    # gate (see test_paper_regime_veto_with_skip_off_in_size_down_mode).
    monkeypatch.setattr(main_orchestrator.settings, "HMM_REGIME_GATE_MODE", "block", raising=False)
    broker, gate = _run(monkeypatch, df, macro=macro, skip_on=False, tmp_path=tmp_path)
    assert broker.submitted == []
    assert gate.skips == [frozenset()]
    assert [r.check_name for r in gate.results[0] if not r.passed] == ["macro_kill_switch"]

    monkeypatch.setattr(main_orchestrator.settings, "HMM_REGIME_GATE_MODE", "block", raising=False)
    broker, _ = _run(monkeypatch, df, macro=macro, skip_on=True, tmp_path=tmp_path)
    assert [o.symbol for o in broker.submitted] == ["AGNC"]


def test_real_hmm_check_blocks_a_buy_with_skip_off_not_on(monkeypatch, tmp_path):
    macro = _macro(vix=15.0, hmm_on=0.05)  # HMM risk-off 0.95 > 0.7, no kill switch
    assert macro.killSwitch is False
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Kelly Target": 0.02, "Price": 10.0}])
    # block mode: in size_down (the default since #1325) the HMM check passes
    # on its own, so pin block to prove the skip is what lets the BUY through.
    monkeypatch.setattr(main_orchestrator.settings, "HMM_REGIME_GATE_MODE", "block", raising=False)
    broker, gate = _run(monkeypatch, df, macro=macro, skip_on=False, tmp_path=tmp_path)
    assert broker.submitted == []
    assert [r.check_name for r in gate.results[0] if not r.passed] == ["hmm_regime"]

    monkeypatch.setattr(main_orchestrator.settings, "HMM_REGIME_GATE_MODE", "block", raising=False)
    broker, _ = _run(monkeypatch, df, macro=macro, skip_on=True, tmp_path=tmp_path)
    assert [o.symbol for o in broker.submitted] == ["AGNC"]


def test_macro_data_unavailable_keeps_the_fail_closed_block(monkeypatch, tmp_path):
    macro = _macro(unavailable=True)  # killSwitch forced True by missing data
    df = _probe_df([
        {"Symbol": "AGNC", "Action Signal": "HOLD", "Action_Signal_Pre_Macro": "BUY",
         "Kelly Target": 0.02, "Price": 10.0},
        {"Symbol": "XOM", "Action Signal": "BUY", "Kelly Target": 0.02, "Price": 10.0},
    ])
    broker, gate = _run(monkeypatch, df, macro=macro, skip_on=True, tmp_path=tmp_path)
    assert broker.submitted == []          # held BUY stays held; the BUY is blocked
    assert gate.skips == [frozenset({"hmm_regime"})]
    assert [r.check_name for r in gate.results[0] if not r.passed] == ["macro_kill_switch"]


def test_no_macro_dto_keeps_kill_switch_holds_held(monkeypatch, tmp_path):
    # With no macro DTO the paper path cannot tell whether the strategy
    # engine's kill switch fired on missing data: HOLD stays HOLD.
    broker, _ = _run(monkeypatch, _held_buy_df(), macro=None, skip_on=True, tmp_path=tmp_path)
    assert broker.submitted == []
    assert main_orchestrator._macro_measured(None) is False
    assert main_orchestrator._macro_measured(_macro()) is True
    assert main_orchestrator._macro_measured(_macro(unavailable=True)) is False


def test_final_df_is_never_mutated(monkeypatch, tmp_path):
    df = _held_buy_df()
    before = df.copy(deep=True)
    _run(monkeypatch, df, macro=_macro(vix=35.0), skip_on=True, tmp_path=tmp_path)
    # final_df is what the advisory path, the state snapshot and the Robinhood
    # queue read: the paper substitution never writes back to it.
    pd.testing.assert_frame_equal(df, before)


def test_entry_snapshot_tagged_regime_gates_skipped(monkeypatch, tmp_path):
    macro = _macro(vix=35.0, hmm_on=0.2)
    broker, _ = _run(monkeypatch, _held_buy_df(), macro=macro, skip_on=True, tmp_path=tmp_path)
    ind = json.loads(broker.submitted[0].decision_context["key_indicators_json"])
    assert ind["regime_gates_skipped"] is True
    assert ind["regime_skipped_risk_checks"] == ["hmm_regime", "macro_kill_switch"]
    assert ind["action_signal_advisory"] == "HOLD"
    assert ind["regime_hmm_risk_off_prob"] == pytest.approx(0.8)
    assert ind["regime_hmm_risk_off_block_threshold"] == pytest.approx(0.7)
    assert ind["regime_macro_kill_switch"] is True
    assert ind["regime_macro_data_unavailable"] is False


def test_entry_snapshot_not_tagged_with_skip_off(monkeypatch, tmp_path):
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Kelly Target": 0.02, "Price": 10.0}])
    broker, _ = _run(monkeypatch, df, macro=_macro(), skip_on=False, tmp_path=tmp_path)
    ind = json.loads(broker.submitted[0].decision_context["key_indicators_json"])
    assert "regime_gates_skipped" not in ind


def test_unmeasured_hmm_probability_is_recorded_as_none(monkeypatch, tmp_path):
    macro = MacroEconomicDTO(yield_curve_10y_2y=0.42, high_yield_oas=3.1, inflation_rate=2.5,
                             sahm_rule_indicator=0.13, vix_value=35.0)
    broker, _ = _run(monkeypatch, _held_buy_df(), macro=macro, skip_on=True, tmp_path=tmp_path)
    ind = json.loads(broker.submitted[0].decision_context["key_indicators_json"])
    assert ind["regime_hmm_risk_off_prob"] is None  # never a fabricated 0.0


# ---------------------------------------------------------------------------
# probe with the skip on
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("skip_on", [True, False])
@pytest.mark.parametrize("regime", [0.25, 0.0])
def test_probe_withheld_or_scaled_by_regime_either_way(monkeypatch, tmp_path, regime, skip_on):
    _probe_on(monkeypatch, weight=0.01, closed=31)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0, "Regime_Multiplier": regime}])
    broker, _ = _run(monkeypatch, df, macro=_macro(), skip_on=skip_on, tmp_path=tmp_path)
    if regime == 0.0:
        assert broker.submitted == []
    else:
        assert broker.submitted[0].qty == pytest.approx(100.0 * regime)


def test_regime_derated_positive_kelly_stands_with_skip_on(monkeypatch, tmp_path):
    # A positive Kelly the regime multiplier derated is not replaced by the
    # probe: the size-down sizing governs.
    _probe_on(monkeypatch, weight=0.01, closed=31)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0,
                     "Kelly Target": 0.0025, "Regime_Multiplier": 0.25}])
    broker, _ = _run(monkeypatch, df, macro=_macro(), skip_on=True, tmp_path=tmp_path)
    assert [(o.symbol, o.qty) for o in broker.submitted] == [("AGNC", pytest.approx(25.0))]


def test_probe_vol_unmeasured_still_withheld_with_skip_on(monkeypatch, tmp_path):
    _probe_on(monkeypatch, weight=0.01, closed=31)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0,
                     "Regime_Multiplier": 0.25, "GARCH_Vol": float("nan")}])
    broker, _ = _run(monkeypatch, df, macro=_macro(), skip_on=True, tmp_path=tmp_path)
    assert broker.submitted == []


# ---------------------------------------------------------------------------
# advisory path / Robinhood queue parity
# ---------------------------------------------------------------------------

_PARITY_FILES = (
    "engine/advisory.py",
    "execution/queue_builder.py",
    "execution/agentic_preflight.py",
    "execution/agentic_order_guard.py",
)


@pytest.mark.parametrize("rel", _PARITY_FILES)
def test_advisory_and_queue_modules_never_read_the_paper_only_names(rel):
    text = (_ROOT / rel).read_text(encoding="utf-8")
    assert "Action_Signal_Pre_Macro" not in text
    assert "PAPER_PIPELINE_SKIP_REGIME_GATES" not in text


def test_agentic_queue_step_never_reads_the_paper_only_names():
    import inspect

    from pipeline.production_steps import AgenticQueueStep

    src = inspect.getsource(AgenticQueueStep)
    assert "Action_Signal_Pre_Macro" not in src
    assert "PAPER_PIPELINE_SKIP_REGIME_GATES" not in src


@dataclass
class _Rec:
    symbol: str
    action: str
    conviction: float
    suggested_position_pct: float = 0.0
    strategy: str = "Momentum"
    rationale: str = "because"


@dataclass
class _RR:
    snapshot: object
    recommendations: list


def test_queue_builder_output_identical_with_skip_on_and_off(monkeypatch):
    from data.robinhood_portfolio import AccountSnapshot
    from execution import queue_builder as qb

    monkeypatch.setattr(main_orchestrator.settings, "MACRO_REGIME_GATE_ENABLED", True, raising=False)
    now = datetime(2026, 6, 30, 17, 0, tzinfo=timezone.utc)  # Tue ~1pm ET

    def _payload(on: bool):
        _skip(monkeypatch, on)
        rr = _RR(
            snapshot=AccountSnapshot(positions={}, buying_power=50_000.0, total_equity=100_000.0,
                                     total_dividends=0.0, fetched_at=now),
            recommendations=[_Rec("NVDA", "BUY", 0.9, suggested_position_pct=0.05)],
        )
        return qb.build_execution_queue(rr, mode="review", now=now, macro_dto=_macro(vix=35.0),
                                        side_effects=False)

    on, off = _payload(True), _payload(False)
    on.pop("generated_at", None)
    off.pop("generated_at", None)
    assert on == off
    # The queue still applies the macro kill switch the paper path skips.
    buys = [i for i in on["intents"] if str(i.get("side", "")).lower() == "buy"]
    assert [i["symbol"] for i in buys] == ["NVDA"], on["intents"]
    assert buys[0]["gate_allowed"] is False
    assert any("macro_kill_switch" in str(r) for r in buys[0]["gate_reasons"]), buys[0]["gate_reasons"]


# ---------------------------------------------------------------------------
# entry-rule "off" values the coordinator sets after merge
# ---------------------------------------------------------------------------

def test_entry_rule_off_values_are_valid_settings():
    from settings import Settings, settings

    # A copy of the conftest-redirected singleton, never
    # Settings.model_construct(): that skips the environment, so its
    # LOCAL_DATA_ROOT is the real ~/.stockpy_local, and validate_assignment's
    # model validator then creates it (and its output/) on the real machine.
    s = settings.model_copy()
    for key, value in (("PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", 0),
                       ("PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", 0),
                       ("PAPER_PIPELINE_MAX_RUNUP_20D", 0.0)):
        Settings.__pydantic_validator__.validate_assignment(s, key, value)
        assert getattr(s, key) == value


def test_entry_rule_off_semantics():
    from execution import paper_entry_rules as per

    # Run-up 0 = off: even a +90% run-up or an unmeasured ROC_20 passes.
    assert per.runup_reason({"ROC_20": 0.9}, 0.0) is None
    assert per.runup_reason({}, 0.0) is None
    assert per.runup_reason({"ROC_20": 0.9}, 0.10) == per.SKIP_RUNUP_ABOVE_MAX
    # Blackout 0 = off, even with no earnings info at all.
    now = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)
    assert per.earnings_blackout_reason(None, date(2026, 11, 23), 0, now) is None
    # Daily cap 0 = unlimited, and an unreadable count does not fail closed.
    budget = per.build_entry_budget(
        max_new_entries_per_day=0, max_positions_per_sector=0, entries_today=None,
        open_symbols=[], sector_by_symbol={},
    )
    assert budget.remaining_entries is None
    assert budget.entry_count_unavailable is False


def test_paper_regime_floor_resizes_kill_switch_held_buys_too(monkeypatch, tmp_path):
    """Stage 3 review: the paper-only floor rescale runs AFTER the macro-held
    BUYs are restored, so they are re-sized like every other paper BUY."""
    s = main_orchestrator.settings
    monkeypatch.setattr(s, "HMM_REGIME_GATE_MODE", "size_down", raising=False)
    monkeypatch.setattr(s, "HMM_BEAR_MIN_SIZE_MULTIPLIER", 0.25, raising=False)
    monkeypatch.setattr(s, "MAX_POSITION_WEIGHT", 0.20, raising=False)
    monkeypatch.setattr(s, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", 0.50, raising=False)
    macro = _macro(vix=35.0, hmm_on=0.1)  # kill switch on; p below both floors
    df = _held_buy_df(**{"Kelly Target": 0.02, "Regime_Multiplier": 0.25})
    broker, _ = _run(monkeypatch, df, macro=macro, skip_on=True, tmp_path=tmp_path)
    # 0.02 x 0.50 / 0.25 = 0.04 of 100k equity at $10 -> 400 shares (not 200).
    assert [(o.symbol, o.qty) for o in broker.submitted] == [("AGNC", pytest.approx(400.0))]


@pytest.mark.parametrize("macro_kw,veto", [
    (dict(vix=15.0, hmm_on=0.05), "hmm_regime"),   # risk-off 0.95 > 0.7
    (dict(vix=35.0, hmm_on=0.9), "macro_kill_switch"),
])
@pytest.mark.parametrize("skip_on", [True, False])
def test_paper_regime_veto_withholds_what_arm_f_measured(monkeypatch, tmp_path, macro_kw, veto, skip_on):
    """Stage 3 review: PAPER_PIPELINE_REGIME_VETO_ENABLED (what adopting S3's
    arm F writes) withholds every paper BUY the regime vetoes would, in
    size_down mode and whatever the skip flag; off, the BUY trades with the
    skip on (the live control)."""
    s = main_orchestrator.settings
    monkeypatch.setattr(s, "HMM_REGIME_GATE_MODE", "size_down", raising=False)
    monkeypatch.setattr(s, "PAPER_PIPELINE_REGIME_VETO_ENABLED", True, raising=False)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Kelly Target": 0.02, "Price": 10.0,
                     "Regime_Multiplier": 0.25}])
    assert main_orchestrator._regime_veto_verdict(df.to_dict("records")[0], _macro(**macro_kw)) == veto
    broker, gate = _run(monkeypatch, df, macro=_macro(**macro_kw), skip_on=skip_on, tmp_path=tmp_path)
    assert broker.submitted == [] and gate.skips == []  # withheld before the risk gate
    if skip_on:
        monkeypatch.setattr(s, "PAPER_PIPELINE_REGIME_VETO_ENABLED", False, raising=False)
        broker, _ = _run(monkeypatch, df, macro=_macro(**macro_kw), skip_on=True, tmp_path=tmp_path)
        assert [o.symbol for o in broker.submitted] == ["AGNC"]


def test_paper_regime_veto_also_withholds_a_macro_held_buy(monkeypatch, tmp_path):
    s = main_orchestrator.settings
    monkeypatch.setattr(s, "HMM_REGIME_GATE_MODE", "size_down", raising=False)
    monkeypatch.setattr(s, "PAPER_PIPELINE_REGIME_VETO_ENABLED", True, raising=False)
    broker, _ = _run(monkeypatch, _held_buy_df(), macro=_macro(vix=35.0), skip_on=True, tmp_path=tmp_path)
    assert broker.submitted == []
