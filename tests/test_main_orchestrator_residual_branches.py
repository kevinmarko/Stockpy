"""
tests/test_main_orchestrator_residual_branches.py
=================================================
Residual branch coverage for ``main_orchestrator.py`` (cloud-credit plan task
T3, ``.claude/cloud_credit_buildout_plan.md``): the fail-closed / telemetry
helpers, the ``_main_body_impl`` / ``main()`` wrappers, and the
``_execute_broker_orders`` branches the existing suites never reach
(account read failure, SELL-side submit errors, earnings blackout with no BUY
candidates, an entry-rule crash, a regime veto that lets the BUY through, a
priority-queue drain error).

Fully offline. The order path reuses the in-memory ``MockBroker`` stack from
``tests/test_execute_broker_orders.py`` / ``tests/test_paper_entry_rules.py``
(no ``FMPPaperBroker`` is ever built); every store is either a hand-written
fake or redirected to a temp DB by the root ``conftest.py``. Fakes with
properties are hand-written classes, never bare ``MagicMock`` (the rule
``tests/test_control_api.py`` pins). Writes are gated with the real
``pipeline/cycle_abandon.py::should_persist`` over a real ``RunContext``.

Branches still uncovered here, and why, are listed in
``docs/test_coverage_analysis.md`` (``main_orchestrator.py`` row).
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

import main_orchestrator as mo
from data.entry_decision_store import EntryDecision, EntryDecisionRecorder, EntryDecisionStore
from execution.broker_base import OrderSide
from tests.test_execute_broker_orders import (
    MockBroker,
    _FakeKillSwitch,
    _install_enabled_broker_stack,
    _make_ts_store,
    _pos,
)
from tests.test_paper_entry_rules import _filters, _flags, _orders, _row, _stack

S = mo.settings
NOW = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Hand-written fakes
# ---------------------------------------------------------------------------

class _Macro:
    """Plain macro DTO stand-in (attributes only)."""

    def __init__(self, *, p=None, threshold=0.7, kill_switch=None, unavailable=False,
                 regime="NEUTRAL"):
        self.hmm_risk_on_probability = p
        self.hmm_risk_off_block_threshold = threshold
        self.killSwitch = kill_switch
        self.data_unavailable = unavailable
        self.market_regime = regime


class _UnreadableMacro:
    """Every attribute the helpers read raises (a broken DTO)."""

    @property
    def data_unavailable(self):
        raise RuntimeError("unreadable")

    @property
    def killSwitch(self):
        raise RuntimeError("unreadable")

    @property
    def hmm_risk_on_probability(self):
        return 0.4

    @property
    def hmm_risk_off_block_threshold(self):
        return "not-a-number"


class _RaisingRow(dict):
    def get(self, *_a, **_k):
        raise RuntimeError("row unreadable")


class _BrokenCtx:
    """A cycle ctx whose macro_dto / dashboard_df reads raise."""

    context_extras: dict = {}

    @property
    def macro_dto(self):
        raise RuntimeError("macro unreadable")

    @property
    def dashboard_df(self):
        raise RuntimeError("df unreadable")


class _Progress:
    def __init__(self):
        self.messages = []
        self.finished = []

    def set_message(self, msg):
        self.messages.append(msg)

    def finish(self, state="succeeded"):
        self.finished.append(state)


class _RaisingProgress(_Progress):
    def set_message(self, msg):
        raise RuntimeError("progress file locked")


def _run_ctx():
    from pipeline.context import RunContext

    return RunContext(
        force_account=False, started_at=datetime.now(), watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda *a, **k: None, build_macro_dto_fn=lambda: None,
        get_provider_fn=lambda: None, fetch_bars_fn=lambda *a: {},
        build_context_extras_fn=lambda *a: {}, advisory_evaluate_fn=lambda *a, **k: None,
    )


# ---------------------------------------------------------------------------
# Data-freshness gate and fetch helpers
# ---------------------------------------------------------------------------

class TestDataIsFresh:
    def test_non_positive_ttl_disables_the_gate(self):
        assert mo._data_is_fresh(0) is False
        assert mo._data_is_fresh(-5) is False

    def test_missing_marker_fails_toward_pulling(self, monkeypatch, tmp_path):
        monkeypatch.setattr(mo, "_DATA_REFRESH_MARKER", str(tmp_path / "absent.txt"))
        assert mo._data_is_fresh(3600) is False

    def test_garbage_marker_fails_toward_pulling(self, monkeypatch, tmp_path):
        marker = tmp_path / "m.txt"
        marker.write_text("not-a-timestamp", encoding="utf-8")
        monkeypatch.setattr(mo, "_DATA_REFRESH_MARKER", str(marker))
        assert mo._data_is_fresh(3600) is False

    @pytest.mark.parametrize("age_s,ttl,expected", [
        (10, 3600, True),       # young marker -> fresh
        (7200, 3600, False),    # older than the TTL -> pull
        (-600, 3600, False),    # future timestamp (clock skew) -> pull
    ])
    def test_age_window(self, monkeypatch, tmp_path, age_s, ttl, expected):
        marker = tmp_path / "m.txt"
        ts = datetime.now(timezone.utc) - timedelta(seconds=age_s)
        marker.write_text(ts.isoformat(), encoding="utf-8")
        monkeypatch.setattr(mo, "_DATA_REFRESH_MARKER", str(marker))
        assert mo._data_is_fresh(ttl) is expected

    def test_mark_then_check_round_trip(self, monkeypatch, tmp_path):
        monkeypatch.setattr(mo, "_DATA_REFRESH_MARKER", str(tmp_path / "rt.txt"))
        mo._mark_data_refreshed()
        assert mo._data_is_fresh(3600) is True


class TestNewSinkIfSupported:
    def test_fetch_fn_with_sink_kwarg_gets_a_sink(self):
        from data.partial_results import PartialResults

        assert isinstance(mo._new_sink_if_supported(lambda symbols, sink=None: None), PartialResults)

    def test_fetch_fn_without_sink_gets_none(self):
        assert mo._new_sink_if_supported(lambda symbols: None) is None

    def test_uninspectable_callable_gets_none(self):
        class _NoSig:
            @property
            def __signature__(self):
                raise ValueError("no signature")

            def __call__(self, *a):
                return None

        assert mo._new_sink_if_supported(_NoSig()) is None


# ---------------------------------------------------------------------------
# run_pipeline context wiring (runner replaced; the steps are covered elsewhere)
# ---------------------------------------------------------------------------

class _CaptureRunner:
    last_ctx = None

    def __init__(self, steps):
        self.steps = steps

    def run(self, ctx, progress=None):
        type(self).last_ctx = ctx


def test_run_pipeline_wires_observe_only_synthetic_and_fabricated_keys(monkeypatch):
    import pipeline.runner as runner_mod
    from pipeline.cycle_abandon import should_persist
    from pipeline.production_steps import _RULE_STUDY_OBSERVE_ONLY_KEY
    from pipeline.synthetic_gate import is_cycle_synthetic, synthetic_reason

    monkeypatch.setattr(runner_mod, "PipelineRunner", _CaptureRunner)
    out = mo.run_pipeline(
        ["aapl"], {}, {}, {},
        data_is_synthetic=True, synthetic_reason="mock_engine",
        macro_raw_fabricated_keys={"VIXCLS"},
        rule_study_observe_only=frozenset({" msft ", "aapl"}),
    )
    ctx = _CaptureRunner.last_ctx
    assert out == (None, None, None)  # the fake runner produced nothing; nothing invented
    assert ctx.context_extras[_RULE_STUDY_OBSERVE_ONLY_KEY] == ["AAPL", "MSFT"]
    assert ctx.context_extras["macro_raw_fabricated_keys"] == frozenset({"VIXCLS"})
    assert is_cycle_synthetic(ctx) and synthetic_reason(ctx) == "mock_engine"
    assert should_persist(ctx) is False


# ---------------------------------------------------------------------------
# Sizing / cash helpers
# ---------------------------------------------------------------------------

class TestKellyLedgerHasModelHistory:
    def test_read_error_fails_closed(self, monkeypatch):
        import sizing.kelly as kelly_mod

        def _boom(_store):
            raise RuntimeError("db locked")

        monkeypatch.setattr(kelly_mod, "cached_closed_trades", _boom)
        tel = MagicMock()
        monkeypatch.setattr(mo, "telemetry", tel)
        assert mo._kelly_ledger_has_model_history() is False
        assert tel.warning.called

    @pytest.mark.parametrize("n_all,expected", [(0, False), (10_000, True)])
    def test_threshold(self, monkeypatch, n_all, expected):
        import sizing.kelly as kelly_mod
        import transactions_store as ts_mod

        monkeypatch.setattr(ts_mod, "TransactionsStore", lambda *a, **k: object())
        monkeypatch.setattr(kelly_mod, "cached_closed_trades", lambda _s: pd.DataFrame())
        monkeypatch.setattr(kelly_mod, "aggregate_kelly_lower_bound",
                            lambda closed, fraction, cap: (0.0, 0, n_all, "tag"))
        assert mo._kelly_ledger_has_model_history() is expected


class TestFillCashDelta:
    def _intent(self, side="buy", qty=10.0, symbol="AAA"):
        return SimpleNamespace(symbol=symbol, qty=qty, side=SimpleNamespace(value=side))

    def test_unparseable_filled_qty_on_buy_spends_intended_cost(self):
        res = SimpleNamespace(status=SimpleNamespace(value="accepted"), filled_qty="x",
                              filled_avg_price=None)
        assert mo._fill_cash_delta(self._intent(), res, {"AAA": 5.0}) == pytest.approx(-50.0)

    def test_unparseable_cycle_price_on_buy_spends_everything(self):
        res = SimpleNamespace(status=SimpleNamespace(value="accepted"), filled_qty=0,
                              filled_avg_price=None)
        assert mo._fill_cash_delta(self._intent(), res, {"AAA": "bad"}) == float("-inf")

    def test_unparseable_fill_price_on_sell_frees_nothing(self):
        res = SimpleNamespace(status=SimpleNamespace(value="filled"), filled_qty=4,
                              filled_avg_price="bad")
        assert mo._fill_cash_delta(self._intent("sell"), res, {"AAA": 5.0}) == 0.0

    def test_rejected_buy_with_no_fill_spends_nothing(self):
        res = SimpleNamespace(status=SimpleNamespace(value="rejected"), filled_qty=0,
                              filled_avg_price=None)
        assert mo._fill_cash_delta(self._intent(), res, {"AAA": 5.0}) == 0.0


# ---------------------------------------------------------------------------
# Macro / regime helpers
# ---------------------------------------------------------------------------

def test_macro_data_unavailable_fails_closed_on_unreadable_dto():
    assert mo._macro_data_unavailable(_UnreadableMacro()) is True
    assert mo._macro_measured(_UnreadableMacro()) is False
    assert mo._macro_measured(None) is False
    assert mo._macro_measured(_Macro(unavailable=False)) is True


def test_paper_regime_skip_off_returns_nothing(monkeypatch):
    monkeypatch.setattr(S, "PAPER_PIPELINE_SKIP_REGIME_GATES", False, raising=False)
    assert mo._paper_regime_skip(_Macro()) == (False, frozenset())


class TestTagRegimeGatesSkipped:
    RISK = frozenset({"hmm_regime", "macro_kill_switch"})

    def _ctx(self, data):
        return {"kind": "entry", "key_indicators_json": json.dumps(data)}

    def test_non_entry_ctx_is_returned_unchanged(self):
        ctx = {"kind": "exit", "key_indicators_json": "{}"}
        assert mo._tag_regime_gates_skipped(ctx, {}, _Macro(), self.RISK) is ctx
        assert mo._tag_regime_gates_skipped(None, {}, _Macro(), self.RISK) is None

    def test_non_dict_json_is_returned_unchanged(self):
        ctx = {"kind": "entry", "key_indicators_json": "[1, 2]"}
        assert mo._tag_regime_gates_skipped(ctx, {}, _Macro(), self.RISK) is ctx

    def test_invalid_json_returns_ctx_and_warns(self, monkeypatch):
        tel = MagicMock()
        monkeypatch.setattr(mo, "telemetry", tel)
        ctx = {"kind": "entry", "key_indicators_json": "{not json"}
        assert mo._tag_regime_gates_skipped(ctx, {}, _Macro(), self.RISK) is ctx
        assert tel.warning.called

    def test_unreadable_macro_values_are_none_not_guessed(self):
        out = mo._tag_regime_gates_skipped(self._ctx({}), {"Action Signal": "BUY"},
                                           _UnreadableMacro(), self.RISK)
        data = json.loads(out["key_indicators_json"])
        assert data["regime_gates_skipped"] is True
        assert data["regime_hmm_risk_off_prob"] == pytest.approx(0.6)
        assert data["regime_hmm_risk_off_block_threshold"] is None
        assert data["regime_macro_kill_switch"] is None
        assert data["regime_macro_data_unavailable"] is True
        assert data["regime_skipped_risk_checks"] == sorted(self.RISK)

    def test_non_finite_and_unparseable_probability(self):
        out = mo._tag_regime_gates_skipped(self._ctx({}), {}, _Macro(p="x", threshold=float("nan")),
                                           self.RISK)
        data = json.loads(out["key_indicators_json"])
        assert data["regime_hmm_risk_off_prob"] is None
        assert data["regime_hmm_risk_off_block_threshold"] is None
        assert data["action_signal_advisory"] is None

    def test_no_macro_dto_records_none(self):
        out = mo._tag_regime_gates_skipped(self._ctx({}), {}, None, self.RISK)
        data = json.loads(out["key_indicators_json"])
        assert data["regime_macro_data_unavailable"] is None
        assert data["regime_hmm_risk_off_prob"] is None

    def test_oversized_json_drops_text_keys_and_marks_truncated(self, monkeypatch):
        import execution.trade_context as tc

        monkeypatch.delattr(tc, "_ENTRY_JSON_BUDGET")  # import fails -> 8000 fallback
        big = {"advisory_rationale": "x" * 9000, "macro_inputs": "small", "keep": 1}
        out = mo._tag_regime_gates_skipped(self._ctx(big), {}, _Macro(p=0.5, kill_switch=False),
                                           self.RISK)
        data = json.loads(out["key_indicators_json"])
        assert data["advisory_rationale"] is None
        assert data["context_status"] == "truncated"
        assert data["macro_inputs"] == "small"  # dropped only as far as needed
        assert data["keep"] == 1
        assert len(out["key_indicators_json"]) <= 8000


def test_safe_decision_context_fails_open(monkeypatch):
    import execution.trade_context as tc

    tel = MagicMock()
    monkeypatch.setattr(mo, "telemetry", tel)

    def _boom(*a, **k):
        raise RuntimeError("context blew up")

    monkeypatch.setattr(tc, "build_entry_context", _boom, raising=False)
    assert mo._safe_decision_context("build_entry_context", "AAA") is None
    assert tel.warning.called
    monkeypatch.setattr(tc, "_t3_non_dict_builder", lambda *a, **k: ["not", "a", "dict"], raising=False)
    assert mo._safe_decision_context("_t3_non_dict_builder", "AAA") is None


class TestPipelineValidationReports:
    def test_off_is_empty(self, monkeypatch):
        monkeypatch.setattr(S, "RISK_GATE_VALIDATION_OWNER_ENABLED", False, raising=False)
        assert mo._pipeline_validation_reports() == {}

    def test_explicit_pass_allows_buys(self, monkeypatch):
        import execution.validation_owner as vo

        monkeypatch.setattr(S, "RISK_GATE_VALIDATION_OWNER_ENABLED", True, raising=False)
        monkeypatch.setattr(vo, "resolve_validation",
                            lambda sid, settings_obj=None: SimpleNamespace(deployable=True, reason="ok"))
        assert mo._pipeline_validation_reports() == {mo.PIPELINE_STRATEGY_ID: True}

    @pytest.mark.parametrize("verdict", [
        SimpleNamespace(deployable=None, reason="stale"),
        RuntimeError("resolver down"),
    ])
    def test_anything_but_a_pass_withholds_buys(self, monkeypatch, verdict):
        import execution.validation_owner as vo

        def _resolve(sid, settings_obj=None):
            if isinstance(verdict, Exception):
                raise verdict
            return verdict

        monkeypatch.setattr(S, "RISK_GATE_VALIDATION_OWNER_ENABLED", True, raising=False)
        monkeypatch.setattr(vo, "resolve_validation", _resolve)
        assert mo._pipeline_validation_reports() == {mo.PIPELINE_STRATEGY_ID: False}


def test_entry_decision_recorder_load_failure_is_none(monkeypatch):
    import data.entry_decision_store as eds

    class _Boom:
        def __init__(self, *a, **k):
            raise RuntimeError("store import broken")

    monkeypatch.setattr(S, "ENTRY_DECISION_LOG_ENABLED", True, raising=False)
    monkeypatch.setattr(eds, "EntryDecisionRecorder", _Boom)
    assert mo._new_entry_decision_recorder("c1", NOW) is None
    monkeypatch.setattr(S, "ENTRY_DECISION_LOG_ENABLED", False, raising=False)
    assert mo._new_entry_decision_recorder("c1", NOW) is None


class TestWouldBeWeight:
    ROW = {"Symbol": "AAA", "Regime_Multiplier": 0.5, "Meta_Label_Composite": 1.0, "GARCH_Vol": 0.2}

    def test_nan_kelly_is_unmeasured(self):
        assert mo._would_be_weight(self.ROW, float("nan"), 0.02) is None

    def test_positive_kelly_wins(self):
        assert mo._would_be_weight(self.ROW, 0.04, 0.02) == pytest.approx(0.04)

    def test_probe_weight_scaled_by_regime(self):
        assert mo._would_be_weight(self.ROW, 0.0, 0.02) == pytest.approx(0.01)

    def test_withheld_probe_is_none(self):
        assert mo._would_be_weight({**self.ROW, "GARCH_Vol": None}, 0.0, 0.02) is None
        assert mo._would_be_weight(self.ROW, 0.0, 0.0) is None

    def test_unreadable_row_never_raises(self):
        assert mo._would_be_weight(_RaisingRow(), 0.0, 0.02) is None


def test_hmm_risk_on_or_none_rejects_bad_values():
    assert mo._hmm_risk_on_or_none(_Macro(p="x")) is None
    assert mo._hmm_risk_on_or_none(_Macro(p=1.5)) is None
    assert mo._hmm_risk_on_or_none(_Macro(p=float("nan"))) is None
    assert mo._hmm_risk_on_or_none(None) is None
    assert mo._hmm_risk_on_or_none(_Macro(p=0.3)) == pytest.approx(0.3)


# ---------------------------------------------------------------------------
# _paper_regime_floor_rows
# ---------------------------------------------------------------------------

def _buy(sym, mult, kelly, post=None, signal="BUY"):
    r = {"Symbol": sym, "Action Signal": signal, "Regime_Multiplier": mult, "Kelly Target": kelly}
    if post is not None:
        r["Kelly_Target_Post_Regime"] = post
    return r


class TestPaperRegimeFloorRows:
    @pytest.fixture(autouse=True)
    def _size_down(self, monkeypatch):
        monkeypatch.setattr(S, "HMM_REGIME_GATE_MODE", "size_down", raising=False)
        monkeypatch.setattr(S, "HMM_BEAR_MIN_SIZE_MULTIPLIER", 0.25, raising=False)
        monkeypatch.setattr(S, "MAX_POSITION_WEIGHT", 0.10, raising=False)
        monkeypatch.setattr(S, "MAX_PORTFOLIO_GROSS", 10.0, raising=False)

    def _floor(self, monkeypatch, value):
        monkeypatch.setattr(S, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", value, raising=False)

    def test_unset_or_block_mode_returns_the_same_objects(self, monkeypatch):
        recs = [_buy("A", 0.25, 0.02)]
        self._floor(monkeypatch, None)
        assert mo._paper_regime_floor_rows(recs, _Macro(p=0.1)) is recs
        self._floor(monkeypatch, 0.5)
        monkeypatch.setattr(S, "HMM_REGIME_GATE_MODE", "block", raising=False)
        assert mo._paper_regime_floor_rows(recs, _Macro(p=0.1)) is recs

    def test_unparseable_floor_withholds_buys_keeps_exits(self, monkeypatch):
        self._floor(monkeypatch, "garbage")
        out = mo._paper_regime_floor_rows(
            [_buy("A", 0.25, 0.02, post=0.03), _buy("B", 1.0, 0.0, signal="SELL")], _Macro(p=0.1))
        assert out[0]["Kelly Target"] == 0.0 and out[0]["Regime_Multiplier"] == 0.0
        assert out[0]["Kelly_Target_Post_Regime"] == 0.0
        assert out[1]["Action Signal"] == "SELL" and out[1]["Regime_Multiplier"] == 1.0

    def test_non_finite_floor_withholds_buys(self, monkeypatch):
        self._floor(monkeypatch, float("nan"))
        out = mo._paper_regime_floor_rows([_buy("A", 0.25, 0.02)], _Macro(p=0.1))
        assert out[0]["Kelly Target"] == 0.0

    def test_floor_equal_to_shared_is_a_noop(self, monkeypatch):
        recs = [_buy("A", 0.25, 0.02)]
        self._floor(monkeypatch, 0.25)
        assert mo._paper_regime_floor_rows(recs, _Macro(p=0.1)) is recs

    @pytest.mark.parametrize("cap", ["bad", 0.0, float("nan")])
    def test_no_usable_position_cap_withholds_buys(self, monkeypatch, cap):
        self._floor(monkeypatch, 0.5)
        monkeypatch.setattr(S, "MAX_POSITION_WEIGHT", cap, raising=False)
        out = mo._paper_regime_floor_rows([_buy("A", 0.25, 0.02)], _Macro(p=0.1))
        assert out[0]["Kelly Target"] == 0.0

    def test_resize_with_measured_p(self, monkeypatch):
        self._floor(monkeypatch, 0.5)
        out = mo._paper_regime_floor_rows(
            [_buy("A", 0.25, 0.02, post=0.03), _buy("H", 1.0, 0.04, signal="HOLD")], _Macro(p=0.1))
        assert out[0]["Regime_Multiplier"] == pytest.approx(0.5)
        assert out[0]["Kelly Target"] == pytest.approx(0.04)          # 0.02 * 0.5/0.25
        assert out[0]["Kelly_Target_Post_Regime"] == pytest.approx(0.06)
        assert out[1]["Kelly Target"] == 0.04                          # non-BUY untouched

    def test_unmeasured_multiplier_row_is_left_as_is(self, monkeypatch):
        self._floor(monkeypatch, 0.5)
        r = _buy("A", "bad", 0.02)
        assert mo._paper_regime_floor_rows([r], _Macro(p=0.1))[0] is r

    def test_no_p_above_shared_floor_uses_the_row_multiplier(self, monkeypatch):
        self._floor(monkeypatch, 0.5)
        out = mo._paper_regime_floor_rows([_buy("A", 0.8, 0.02)], _Macro(p=None))
        assert out[0]["Regime_Multiplier"] == pytest.approx(0.8)
        assert out[0]["Kelly Target"] == pytest.approx(0.02)

    def test_no_p_at_shared_floor_with_higher_paper_floor(self, monkeypatch):
        self._floor(monkeypatch, 0.5)
        out = mo._paper_regime_floor_rows([_buy("A", 0.25, 0.02)], _Macro(p=None))
        assert out[0]["Regime_Multiplier"] == pytest.approx(0.5)

    def test_no_p_with_lower_paper_floor_withholds(self, monkeypatch):
        self._floor(monkeypatch, 0.1)
        out = mo._paper_regime_floor_rows([_buy("A", 0.25, 0.02)], None)
        assert out[0]["Regime_Multiplier"] == 0.0 and out[0]["Kelly Target"] == 0.0

    def test_unparseable_kelly_is_skipped_not_invented(self, monkeypatch):
        self._floor(monkeypatch, 0.5)
        out = mo._paper_regime_floor_rows([_buy("A", 0.25, "x")], _Macro(p=0.1))
        assert out[0]["Kelly Target"] == "x"
        assert out[0]["Regime_Multiplier"] == pytest.approx(0.5)

    def test_gross_cap_shrinks_kelly_target_only(self, monkeypatch):
        self._floor(monkeypatch, 0.5)
        monkeypatch.setattr(S, "MAX_PORTFOLIO_GROSS", 0.10, raising=False)
        out = mo._paper_regime_floor_rows(
            [_buy("A", 0.25, 0.04, post=0.04), _buy("B", 0.25, 0.04, post=0.04)], _Macro(p=0.1))
        assert sum(r["Kelly Target"] for r in out) == pytest.approx(0.10)
        assert out[0]["Kelly_Target_Post_Regime"] == pytest.approx(0.08)  # pre-gross, untouched

    def test_unparseable_gross_cap_skips_the_shrink(self, monkeypatch):
        self._floor(monkeypatch, 0.5)
        monkeypatch.setattr(S, "MAX_PORTFOLIO_GROSS", "bad", raising=False)
        out = mo._paper_regime_floor_rows([_buy("A", 0.25, 0.04)], _Macro(p=0.1))
        assert out[0]["Kelly Target"] == pytest.approx(0.08)


class TestRegimeVetoVerdict:
    def test_advisory_marker_is_a_kill_switch_veto(self):
        assert mo._regime_veto_verdict({"Action_Signal_Advisory": "HOLD"}, _Macro(p=0.9)) == "macro_kill_switch"

    def test_kill_switch_on_with_gate_on(self, monkeypatch):
        monkeypatch.setattr(S, "MACRO_REGIME_GATE_ENABLED", True, raising=False)
        assert mo._regime_veto_verdict({}, _Macro(p=0.9, kill_switch=True)) == "macro_kill_switch"

    def test_hmm_threshold(self):
        assert mo._regime_veto_verdict({}, _Macro(p=0.1, threshold=0.7)) == "hmm_regime"
        assert mo._regime_veto_verdict({}, _Macro(p=0.9, threshold=0.7)) is None

    def test_unavailable(self):
        assert mo._regime_veto_verdict({}, None) == "unavailable"
        assert mo._regime_veto_verdict({}, _Macro(p=0.5, threshold=float("nan"))) == "unavailable"

    def test_unreadable_row_never_raises(self):
        assert mo._regime_veto_verdict(_RaisingRow(), _Macro(p=0.5)) == "unavailable"


def test_kill_switch_active_now_reads_or_returns_none(monkeypatch):
    import execution.order_manager as om

    monkeypatch.setattr(om, "GlobalKillSwitch", lambda *a, **k: _FakeKillSwitch(active=True))
    assert mo._kill_switch_active_now() is True

    class _Broken:
        def is_active(self):
            raise OSError("sentinel unreadable")

    monkeypatch.setattr(om, "GlobalKillSwitch", lambda *a, **k: _Broken())
    assert mo._kill_switch_active_now() is None


# ---------------------------------------------------------------------------
# Entry-decision log helpers (recorder, publish, flush)
# ---------------------------------------------------------------------------

def _recorder(*symbols):
    rec = EntryDecisionRecorder("cyc-t3", NOW, mo.PIPELINE_STRATEGY_ID)
    for s in symbols:
        rec.record(EntryDecision(symbol=s, outcome="taken", reason="submitted"))
    return rec


class TestPublishEntryCandidates:
    def test_none_inputs_are_noops(self):
        out = {}
        mo._publish_entry_candidates(None, out)
        mo._publish_entry_candidates(_recorder("A"), None)
        assert out == {}

    def test_reorders_by_loop_order_and_lists_open_at_start(self):
        out = {}
        mo._publish_entry_candidates(
            _recorder("CCC", "AAA", "ZZZ"), out,
            loop_order=["aaa", "ccc", "aaa"], open_at_start=["held"], kill_switch_active=False,
        )
        assert [c["symbol"] for c in out["candidates"]] == ["AAA", "CCC", "ZZZ"]
        assert out["open_at_start"] == [{"symbol": "HELD", "entry_ts": None}]
        assert out["kill_switch_active"] is False
        assert out["cycle_id"] == "cyc-t3"

    def test_failure_clears_the_output(self):
        class _Broken:
            def decisions(self):
                raise RuntimeError("recorder broken")

        out = {"stale": 1}
        mo._publish_entry_candidates(_Broken(), out)
        assert out == {}


class TestRecordEntryDecision:
    def test_none_recorder_is_a_noop(self):
        mo._record_entry_decision(None, "AAA", "taken", "submitted")

    def test_nan_sector_is_none_and_missing_kelly_is_none(self):
        rec = _recorder()
        mo._record_entry_decision(rec, "aaa", "skipped", "x", {"Sector": "nan"})
        d = rec.decisions()[0]
        assert d.symbol == "AAA" and d.sector is None and d.kelly_target is None
        assert d.signal is None

    def test_record_failure_never_raises(self):
        class _Broken:
            def record(self, *_a, **_k):
                raise RuntimeError("full")

        mo._record_entry_decision(_Broken(), "AAA", "taken", "submitted", {"Sector": "Tech"})


class TestFlushEntryDecisions:
    def test_no_recorder_is_false(self):
        assert asyncio.run(mo._flush_entry_decisions(None, lambda: True)) is False

    def test_empty_recorder_is_true_and_writes_nothing(self):
        assert asyncio.run(mo._flush_entry_decisions(_recorder(), None)) is True
        assert EntryDecisionStore().read_frame().empty

    def test_no_gate_fails_closed(self):
        assert asyncio.run(mo._flush_entry_decisions(_recorder("A"), None)) is False
        assert EntryDecisionStore().read_frame().empty

    def test_synthetic_cycle_writes_nothing(self):
        from pipeline.cycle_abandon import should_persist
        from pipeline.synthetic_gate import mark_cycle_synthetic

        ctx = _run_ctx()
        mark_cycle_synthetic(ctx, "mock_engine")
        assert asyncio.run(mo._flush_entry_decisions(_recorder("A"), lambda: should_persist(ctx))) is False
        assert EntryDecisionStore().read_frame().empty

    def test_abandoned_cycle_writes_nothing(self):
        from pipeline.cycle_abandon import close_cycle, should_persist

        ctx = _run_ctx()
        close_cycle(ctx)
        assert asyncio.run(mo._flush_entry_decisions(_recorder("A"), lambda: should_persist(ctx))) is False
        assert EntryDecisionStore().read_frame().empty

    def test_real_cycle_writes_rows(self):
        from pipeline.cycle_abandon import should_persist

        ctx = _run_ctx()
        assert asyncio.run(mo._flush_entry_decisions(_recorder("A", "B"), lambda: should_persist(ctx))) is True
        assert sorted(EntryDecisionStore().read_frame()["symbol"]) == ["A", "B"]

    def test_store_failure_is_false_and_non_fatal(self, monkeypatch):
        import data.entry_decision_store as eds

        class _BrokenStore:
            def write_cycle(self, _rec):
                raise RuntimeError("disk full")

        monkeypatch.setattr(eds, "EntryDecisionStore", _BrokenStore)
        assert asyncio.run(mo._flush_entry_decisions(_recorder("A"), lambda: True)) is False


def test_finite_or_none():
    assert mo._finite_or_none(None) is None
    assert mo._finite_or_none(True) is None
    assert mo._finite_or_none("x") is None
    assert mo._finite_or_none(float("inf")) is None
    assert mo._finite_or_none("1.5") == pytest.approx(1.5)


def test_all_entry_rule_verdicts_errors_and_offs():
    class _Rules:
        def earnings_blackout_reason(self, *a):
            raise RuntimeError("earnings blew up")

        def runup_reason(self, row, mx):
            return None

        def row_sector(self, row):
            return "Tech"

    common = dict(cooldown_days=1, cooldown_symbols={"AAA"}, earnings_blackout_days=2,
                  earnings_info={}, earnings_today_et=NOW.date(), now=NOW, max_runup_20d=0.1,
                  entry_budget=None, caps_on=True)
    out = mo._all_entry_rule_verdicts(_Rules(), {}, "AAA", **common)
    assert out == {"rule_cooldown": "stop_reentry_cooldown", "rule_earnings": "error",
                   "rule_runup": None, "rule_caps": "error"}
    out = mo._all_entry_rule_verdicts(None, {}, "AAA", **{**common, "cooldown_days": 0})
    assert out["rule_cooldown"] == "off" and out["rule_runup"] == "error"
    out = mo._all_entry_rule_verdicts(_Rules(), {}, "AAA", **{**common, "earnings_today_et": None})
    assert out["rule_earnings"] == "error"


def test_gate_reason_from_result_stale_quote():
    assert mo._gate_reason_from_result(SimpleNamespace(error_message="Stale quote for X", status=None)) == "stale_quote"


# ---------------------------------------------------------------------------
# Snapshot helpers
# ---------------------------------------------------------------------------

def test_json_safe_numpy_floats_and_containers():
    out = mo._json_safe({"a": np.float32("nan"), "b": [np.float32(1.5), (float("inf"),)], "c": "x"})
    assert out["a"] is None and out["b"][0] == pytest.approx(1.5) and out["b"][1] == [None]
    assert out["c"] == "x"


def test_macro_raw_reading_degrades():
    class _BadDict(dict):
        def get(self, *_a, **_k):
            raise RuntimeError("bad")

    assert mo._macro_raw_reading(_BadDict(), "VIXCLS") is None
    assert mo._macro_raw_reading({"VIXCLS": 15.0}, "VIXCLS", {"VIXCLS"}) is None
    assert mo._macro_raw_reading(["not", "dict"], "VIXCLS") is None
    assert mo._macro_raw_reading({"VIXCLS": "15.5"}, "VIXCLS") == pytest.approx(15.5)


def test_snapshot_regime_label_skips_blank():
    assert mo._snapshot_regime_label("  ", {"market_regime": "RISK ON"}) == "RISK ON"
    assert mo._snapshot_regime_label(None, {}) == "UNKNOWN"


def test_live_weight_deployability_for_snapshot_never_fabricates(monkeypatch):
    import shared.live_weight_deployability as lwd

    monkeypatch.setattr(lwd, "live_weight_deployability", lambda: {"status": "unavailable"})
    assert mo._live_weight_deployability_for_snapshot() is None
    monkeypatch.setattr(lwd, "live_weight_deployability", lambda: {"status": "ok", "x": 1})
    assert mo._live_weight_deployability_for_snapshot() == {"status": "ok", "x": 1}

    def _boom():
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(lwd, "live_weight_deployability", _boom)
    assert mo._live_weight_deployability_for_snapshot() is None


# ---------------------------------------------------------------------------
# _validate_dashboard
# ---------------------------------------------------------------------------

class TestValidateDashboard:
    DF = pd.DataFrame([{"Symbol": "AAA"}])

    def _schema(self, monkeypatch, exc):
        class _Schema:
            @staticmethod
            def validate(df, lazy=True):
                raise exc

        monkeypatch.setattr(mo.config, "DashboardSchema", _Schema)
        monkeypatch.setattr(mo, "telemetry", MagicMock())

    def test_unreadable_failure_cases_still_reported(self, monkeypatch):
        import pandera as pa

        class _Errs(pa.errors.SchemaErrors):
            def __init__(self):
                Exception.__init__(self, "fake schema errors")

            @property
            def failure_cases(self):
                raise RuntimeError("no cases")

            def __str__(self):
                return "fake schema errors"

        self._schema(monkeypatch, _Errs())
        assert mo._validate_dashboard(self.DF, strict=False) is False
        args = mo.telemetry.error.call_args.args
        assert args[1] == -1

    def test_generic_error_non_strict_returns_false(self, monkeypatch):
        self._schema(monkeypatch, ValueError("coercion"))
        assert mo._validate_dashboard(self.DF, strict=False) is False

    def test_generic_error_strict_raises_fatal(self, monkeypatch):
        self._schema(monkeypatch, ValueError("coercion"))
        with pytest.raises(mo.PipelineFatalError):
            mo._validate_dashboard(self.DF, strict=True)


# ---------------------------------------------------------------------------
# _build_daily_summary
# ---------------------------------------------------------------------------

class _FakeTxStore:
    frame: pd.DataFrame = pd.DataFrame()

    def closed_trades_df(self):
        return self.frame


class TestBuildDailySummary:
    def _store(self, monkeypatch, frame):
        import transactions_store as ts_mod

        store = _FakeTxStore()
        store.frame = frame
        monkeypatch.setattr(ts_mod, "TransactionsStore", lambda *a, **k: store)

    def test_malformed_row_is_skipped_others_counted(self, monkeypatch):
        today = pd.Timestamp(datetime.now(timezone.utc).date()) + pd.Timedelta(hours=15)
        self._store(monkeypatch, pd.DataFrame([
            {"exit_ts": today, "entry_price": 10.0, "exit_price": 12.0, "shares": 5, "side": "long",
             "strategy": "main_pipeline"},
            {"exit_ts": today, "entry_price": "bad", "exit_price": 12.0, "shares": 5, "side": "long",
             "strategy": "main_pipeline"},
            {"exit_ts": today, "entry_price": 10.0, "exit_price": 8.0, "shares": 2, "side": "short",
             "strategy": None},
        ]))
        ctx = _run_ctx()
        ctx.dashboard_df = pd.DataFrame([{"Symbol": "A"}])
        pnl, warnings = mo._build_daily_summary(ctx)
        assert pnl == {"main_pipeline": pytest.approx(10.0), "unattributed": pytest.approx(4.0)}
        assert warnings == []

    def test_store_failure_gives_empty_pnl(self, monkeypatch):
        import transactions_store as ts_mod

        def _boom(*a, **k):
            raise RuntimeError("db locked")

        monkeypatch.setattr(ts_mod, "TransactionsStore", _boom)
        pnl, _ = mo._build_daily_summary(_run_ctx())
        assert pnl == {}

    def test_broken_ctx_degrades_every_warning_check(self, monkeypatch):
        import pipeline.synthetic_gate as sg

        self._store(monkeypatch, pd.DataFrame())
        monkeypatch.setattr(sg, "is_cycle_synthetic", lambda ctx: True)

        def _boom(_reason):
            raise RuntimeError("describe broken")

        monkeypatch.setattr(sg, "describe_reason", _boom)
        pnl, warnings = mo._build_daily_summary(_BrokenCtx())
        assert pnl == {} and warnings == []

    def test_synthetic_and_kill_switch_warnings(self, monkeypatch):
        from pipeline.synthetic_gate import mark_cycle_synthetic

        self._store(monkeypatch, pd.DataFrame())
        ctx = _run_ctx()
        mark_cycle_synthetic(ctx, "mock_engine")
        ctx.macro_dto = _Macro(kill_switch=True, regime="RECESSION")
        _, warnings = mo._build_daily_summary(ctx)
        assert warnings[0].startswith("SYNTHETIC DATA")
        assert any("RECESSION" in w for w in warnings)
        assert warnings[-1].startswith("No signals")


# ---------------------------------------------------------------------------
# _main_body_impl / main()
# ---------------------------------------------------------------------------

class _FakeAsyncRunner:
    instances: list = []

    def __init__(self, steps):
        self.steps = [type(s).__name__ for s in steps]
        self.ctx = None
        type(self).instances.append(self)

    async def run(self, ctx, progress=None):
        from pipeline.synthetic_gate import mark_cycle_synthetic

        self.ctx = ctx
        mark_cycle_synthetic(ctx, "mock_engine")
        ctx.macro_dto = "macro-sentinel"


class TestMainBodyImpl:
    @pytest.fixture(autouse=True)
    def _fake_runner(self, monkeypatch):
        import observability.alerts as alerts
        import pipeline.runner as runner_mod

        _FakeAsyncRunner.instances = []
        monkeypatch.setattr(runner_mod, "AsyncPipelineRunner", _FakeAsyncRunner)
        self.summaries = []
        monkeypatch.setattr(alerts, "send_daily_summary", lambda p, w: self.summaries.append((p, w)))
        monkeypatch.setattr(mo, "_build_daily_summary", lambda ctx: ({}, ["w"]))

    def test_fresh_data_skips_the_interval_cycle(self, monkeypatch):
        monkeypatch.setattr(mo, "_data_is_fresh", lambda ttl: True)
        assert asyncio.run(mo._main_body_impl(True, force=False)) is mo.CYCLE_SKIPPED
        assert _FakeAsyncRunner.instances == []

    @pytest.mark.parametrize("mode,steps", [
        ("data", ["AsyncDataFetchStep"]),
        ("metrics", ["AsyncDataFetchStep", "RunPipelineStep"]),
    ])
    def test_partial_modes_select_their_steps(self, mode, steps):
        progress = _Progress()
        out = asyncio.run(mo._main_body_impl(True, mode=mode, progress=progress))
        assert out == "macro-sentinel"
        runner = _FakeAsyncRunner.instances[-1]
        assert runner.steps == steps
        assert progress.messages and "mock_engine" not in progress.messages[0]  # human text
        assert self.summaries == [({}, ["w"])]

    def test_cycle_is_closed_after_the_run(self):
        from pipeline.cycle_abandon import should_persist

        asyncio.run(mo._main_body_impl(True, mode="data"))
        assert should_persist(_FakeAsyncRunner.instances[-1].ctx) is False

    def test_progress_message_failure_and_summary_failure_are_non_fatal(self, monkeypatch):
        import observability.alerts as alerts

        def _boom(p, w):
            raise RuntimeError("smtp down")

        monkeypatch.setattr(alerts, "send_daily_summary", _boom)
        tel = MagicMock()
        monkeypatch.setattr(mo, "telemetry", tel)
        assert asyncio.run(mo._main_body_impl(True, mode="data", progress=_RaisingProgress())) == "macro-sentinel"
        assert tel.warning.called


def test_main_merges_dry_run_and_cancels_heartbeat(monkeypatch):
    seen = {}

    async def _body(effective_dry_run, strict=False):
        await asyncio.sleep(0)  # let the heartbeat task start before it is cancelled
        seen["dry_run"] = effective_dry_run
        seen["strict"] = strict

    async def _hb(output_dir, interval=60):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            seen["hb_cancelled"] = True
            raise

    loads = []
    monkeypatch.setattr(mo, "_load_dotenv", lambda path, override=False: loads.append((path, override)))
    monkeypatch.setattr(mo, "_main_body", _body)
    monkeypatch.setattr(mo, "_heartbeat", _hb)
    monkeypatch.setattr(S, "DRY_RUN", True, raising=False)

    async def _go():
        await mo.main(dry_run=False, strict=True)

    asyncio.run(_go())
    assert seen == {"dry_run": True, "strict": True, "hb_cancelled": True}
    assert loads == [(mo.ENV_PATH, False)]


def test_main_cancels_heartbeat_when_body_raises(monkeypatch):
    cancelled = []

    async def _body(effective_dry_run, strict=False):
        await asyncio.sleep(0)
        raise mo.PipelineFatalError("boom")

    async def _hb(output_dir, interval=60):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(mo, "_load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(mo, "_main_body", _body)
    monkeypatch.setattr(mo, "_heartbeat", _hb)
    monkeypatch.setattr(S, "DRY_RUN", False, raising=False)
    with pytest.raises(mo.PipelineFatalError):
        asyncio.run(mo.main())
    assert cancelled == [True]


# ---------------------------------------------------------------------------
# _execute_broker_orders residual branches (MockBroker stack, offline)
# ---------------------------------------------------------------------------

def _log(monkeypatch, on=True):
    monkeypatch.setattr(S, "ENTRY_DECISION_LOG_ENABLED", on, raising=False)


def _go(df, **kw):
    kw.setdefault("may_persist", lambda: True)
    kw.setdefault("cycle_id", "cyc-t3")
    asyncio.run(mo._execute_broker_orders(df, dry_run=False, **kw))


def _decisions():
    return EntryDecisionStore().read_frame()


class _NoAccountBroker(MockBroker):
    async def get_account(self):
        raise RuntimeError("account endpoint down")


def test_account_read_failure_withholds_buys_but_exits_still_run(monkeypatch):
    _flags(monkeypatch)
    broker = _NoAccountBroker(positions=[_pos("HELD", 4.0)])
    _install_enabled_broker_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(),
                                  kill_switch=_FakeKillSwitch(active=False))
    _go(pd.DataFrame([_row("NEW", "BUY", 0.05, 20.0), _row("HELD", "SELL", 0.0, 50.0)]))
    assert _orders(broker) == [("HELD", OrderSide.SELL, 4.0)]


def test_kill_switch_on_a_sell_aborts_and_logs_unreached_buys(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)
    broker = MockBroker(positions=[_pos("HELD", 4.0)])
    _install_enabled_broker_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(),
                                  kill_switch=_FakeKillSwitch(active=True))
    _go(pd.DataFrame([_row("HELD", "SELL", 0.0, 50.0), _row("NEW", "BUY", 0.05, 20.0)]))
    assert broker.submitted == []
    rows = _decisions()
    assert list(rows["symbol"]) == ["NEW"]
    assert (rows.iloc[0]["outcome"], rows.iloc[0]["reason"]) == ("skipped", "kill_switch")


def test_kill_switch_abort_without_log_is_quiet(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch, on=False)
    broker = MockBroker()
    _install_enabled_broker_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(),
                                  kill_switch=_FakeKillSwitch(active=True))
    _go(pd.DataFrame([_row("NEW", "BUY", 0.05, 20.0)]))
    assert broker.submitted == []
    assert _decisions().empty


def test_sell_submit_error_is_non_fatal_and_writes_no_entry_row(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)
    broker = MockBroker(positions=[_pos("HELD", 4.0)], raise_on_symbols={"HELD"})
    _install_enabled_broker_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(),
                                  kill_switch=_FakeKillSwitch(active=False))
    _go(pd.DataFrame([_row("HELD", "SELL", 0.0, 50.0), _row("NEW", "BUY", 0.05, 20.0)]))
    assert [o[0] for o in _orders(broker)] == ["NEW"]
    assert list(_decisions()["symbol"]) == ["NEW"]


def test_blank_symbol_rows_are_skipped(monkeypatch):
    _flags(monkeypatch)
    broker, _ = _stack(monkeypatch)
    _go(pd.DataFrame([_row("", "BUY", 0.05, 20.0), _row("AAA", "BUY", 0.05, 20.0)]))
    assert [o[0] for o in _orders(broker)] == ["AAA"]


def test_earnings_blackout_with_no_buy_candidates_reads_no_earnings(monkeypatch):
    import data.historical_store as hs

    _flags(monkeypatch)
    _filters(monkeypatch, blackout=3)
    calls = []

    def _read(self, symbols, on_or_after):
        calls.append(symbols)
        return {}

    monkeypatch.setattr(hs.HistoricalStore, "__init__", lambda self, *a, **k: None)
    monkeypatch.setattr(hs.HistoricalStore, "next_earnings_by_symbol", _read)
    broker = MockBroker(positions=[_pos("HELD", 4.0)])
    _install_enabled_broker_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(),
                                  kill_switch=_FakeKillSwitch(active=False))
    _go(pd.DataFrame([_row("HELD", "SELL", 0.0, 50.0), _row("HOLDX", "HOLD", 0.03, 10.0)]))
    assert calls == []
    assert _orders(broker) == [("HELD", OrderSide.SELL, 4.0)]


def test_entry_rule_crash_withholds_only_that_buy(monkeypatch):
    import execution.paper_entry_rules as per

    _flags(monkeypatch)
    _filters(monkeypatch, runup=0.10)
    real = per.runup_reason

    def _runup(row, mx):
        if row.get("Symbol") == "BAD":
            raise RuntimeError("ROC column corrupt")
        return real(row, mx)

    monkeypatch.setattr(per, "runup_reason", _runup)
    broker, tel = _stack(monkeypatch)
    _go(pd.DataFrame([_row("BAD", "BUY", 0.05, 20.0, ROC_20=0.0), _row("OK", "BUY", 0.05, 20.0, ROC_20=0.0)]))
    assert [o[0] for o in _orders(broker)] == ["OK"]
    info = " ".join(str(c.args[0]) % c.args[1:] for c in tel.info.call_args_list if c.args)
    assert "entry_rules_error=1" in info


def test_regime_veto_on_but_regime_healthy_lets_the_buy_through(monkeypatch):
    _flags(monkeypatch)
    monkeypatch.setattr(S, "PAPER_PIPELINE_REGIME_VETO_ENABLED", True, raising=False)
    monkeypatch.setattr(S, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.7, raising=False)
    broker, _ = _stack(monkeypatch)
    _go(pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0)]),
        macro_dto=_Macro(p=0.9, threshold=0.7, kill_switch=False))
    assert [o[0] for o in _orders(broker)] == ["AAA"]


def test_queue_drain_error_on_a_buy_is_logged_and_the_drain_continues(monkeypatch):
    """An error inside the deferred submit (here: the entry cap check at drain
    time) on one BUY is caught by the drain loop; the next queued order still
    goes out, and the failed BUY gets an ``order_error`` decision row."""
    import execution.paper_entry_rules as per

    _flags(monkeypatch, sector=5, queue=True)
    _log(monkeypatch)
    real_check = per.EntryBudget.check
    calls: dict = {}

    def _check(self, sector):
        calls[sector] = calls.get(sector, 0) + 1
        # 1st call: the log's pure verdict; 2nd: the loop's cap check;
        # 3rd: the submission-time check -> fail only there.
        if sector == "Energy" and calls[sector] >= 3:
            raise RuntimeError("budget state corrupt")
        return real_check(self, sector)

    monkeypatch.setattr(per.EntryBudget, "check", _check)
    broker, tel = _stack(monkeypatch)
    _go(pd.DataFrame([_row("BAD", "BUY", 0.05, 20.0, "Energy"), _row("OK", "BUY", 0.04, 20.0, "Tech")]))
    assert [o[0] for o in _orders(broker)] == ["OK"]
    err = " ".join(str(c.args[0]) % c.args[1:] for c in tel.error.call_args_list if c.args)
    assert "BAD" in err
    rows = _decisions().set_index("symbol")
    assert rows.loc["BAD", "reason"] == "order_error"
    assert "budget state corrupt" in str(rows.loc["BAD", "detail"])
    assert rows.loc["OK", "outcome"] == "taken"
    assert math.isfinite(float(rows.loc["OK", "kelly_target"]))


def test_tag_regime_truncation_skips_none_keys_and_stops_when_out_of_keys():
    risk = frozenset({"hmm_regime"})
    ctx = {"kind": "entry", "key_indicators_json": json.dumps(
        {"advisory_rationale": None, "macro_inputs": "m" * 9000})}
    data = json.loads(mo._tag_regime_gates_skipped(ctx, {}, None, risk)["key_indicators_json"])
    assert data["macro_inputs"] is None and data["context_status"] == "truncated"
    # Nothing droppable is big: the loop runs out of keys and keeps the text whole.
    ctx = {"kind": "entry", "key_indicators_json": json.dumps({"keep": "k" * 9000})}
    data = json.loads(mo._tag_regime_gates_skipped(ctx, {}, None, risk)["key_indicators_json"])
    assert len(data["keep"]) == 9000 and "context_status" not in data


def test_snapshot_rotation_failure_keeps_the_live_snapshot(monkeypatch, tmp_path):
    import scripts.snapshot_diff as sd

    def _boom(*a, **k):
        raise OSError("history dir read-only")

    monkeypatch.setattr(S, "OUTPUT_DIR", tmp_path, raising=False)
    monkeypatch.setattr(sd, "rotate_snapshot", _boom)
    recs = [SimpleNamespace(symbol="  "), SimpleNamespace(symbol="aapl")]
    mo._write_state_snapshot(
        {"VIXCLS": 15.0}, pd.DataFrame([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1}]),
        ["AAPL"], recommendations=recs,
    )
    data = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
    assert data["tickers"] == ["AAPL"]


def test_paper_regime_floor_keeps_a_zero_kelly_buy_at_zero(monkeypatch):
    monkeypatch.setattr(S, "HMM_REGIME_GATE_MODE", "size_down", raising=False)
    monkeypatch.setattr(S, "HMM_BEAR_MIN_SIZE_MULTIPLIER", 0.25, raising=False)
    monkeypatch.setattr(S, "MAX_POSITION_WEIGHT", 0.10, raising=False)
    monkeypatch.setattr(S, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", 0.5, raising=False)
    out = mo._paper_regime_floor_rows([_buy("A", 0.25, 0.0, post=0.0)], _Macro(p=0.1))
    assert out[0]["Regime_Multiplier"] == pytest.approx(0.5)
    assert out[0]["Kelly Target"] == 0.0 and out[0]["Kelly_Target_Post_Regime"] == 0.0


def test_queue_drain_error_on_a_sell_writes_no_entry_row(monkeypatch):
    _flags(monkeypatch, queue=True)
    _log(monkeypatch)
    broker = MockBroker(positions=[_pos("HELD", 4.0)], raise_on_symbols={"HELD"})
    _install_enabled_broker_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(),
                                  kill_switch=_FakeKillSwitch(active=False))
    _go(pd.DataFrame([_row("HELD", "SELL", 0.0, 50.0), _row("NEW", "BUY", 0.05, 20.0)]))
    assert [o[0] for o in _orders(broker)] == ["NEW"]
    assert list(_decisions()["symbol"]) == ["NEW"]
