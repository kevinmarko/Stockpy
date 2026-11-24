"""
tests/test_entry_decision_orchestrator_hooks.py
===============================================
The entry-decision log hooks in main_orchestrator._execute_broker_orders
(data/entry_decision_store.py): every main_pipeline paper BUY candidate is
recorded as taken or skipped with a reason and flushed once in the ``finally``.

Fully offline: reuses the MockBroker stack from tests/test_paper_entry_rules.py;
the store is redirected to a temp DB per test by conftest's
``_isolate_entry_decision_db_in_tests``. Measurement must never change orders.
"""

from __future__ import annotations

import asyncio

import pandas as pd
import pytest

import main_orchestrator
from data.entry_decision_store import EntryDecisionStore
from execution.broker_base import OrderSide
from tests.test_execute_broker_orders import (
    MockBroker,
    _FakeKillSwitch,
    _install_enabled_broker_stack,
    _make_ts_store,
)
from tests.test_paper_entry_rules import (
    _RejectSymbolsGate,
    _filters,
    _flags,
    _orders,
    _row,
    _stack,
)


def _go(df, *, dry_run=False, may_persist=lambda: True):
    asyncio.run(main_orchestrator._execute_broker_orders(
        df, dry_run=dry_run, may_persist=may_persist, cycle_id="cyc-test",
    ))


def _rows():
    return EntryDecisionStore().read_frame()


def _log(monkeypatch, enabled=True):
    monkeypatch.setattr(main_orchestrator.settings, "ENTRY_DECISION_LOG_ENABLED", enabled, raising=False)


def _one(rows, symbol):
    sub = rows[rows["symbol"] == symbol]
    assert len(sub) == 1
    return sub.iloc[0]


def test_taken_buy_is_logged_with_price_sizing_and_rule_columns(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)
    broker, _ = _stack(monkeypatch)
    _go(pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")]))
    assert len(broker.submitted) == 1
    r = _one(_rows(), "AAA")
    assert r["outcome"] == "taken"
    assert r["reason"] == "submitted"
    assert r["decision_price"] == pytest.approx(20.0, abs=1e-9)
    assert r["price_source"] == "dashboard_price"
    assert r["sizing_source"] is not None and str(r["sizing_source"]) != "nan"
    assert r["kelly_target"] == pytest.approx(0.05, abs=1e-9)
    for col in ("rule_runup", "rule_earnings", "rule_cooldown", "rule_caps"):
        v = r[col]
        assert v is None or isinstance(v, str) or pd.isna(v)
        assert v != 0


def test_runup_cap_skips_and_logs_value_and_threshold(monkeypatch):
    _flags(monkeypatch)
    _filters(monkeypatch, runup=0.10)
    _log(monkeypatch)
    broker, _ = _stack(monkeypatch)
    _go(pd.DataFrame([
        _row("HOT", "BUY", 0.05, 20.0, "Tech", ROC_20=0.25),
        _row("OK", "BUY", 0.05, 20.0, "Health", ROC_20=0.01),
    ]))
    assert [o[0] for o in _orders(broker)] == ["OK"]
    rows = _rows()
    r = _one(rows, "HOT")
    assert r["outcome"] == "skipped"
    assert r["reason"] == "runup_20d_above_max"
    assert r["rule_value"] == pytest.approx(0.25, abs=1e-9)
    assert r["roc_20"] == pytest.approx(0.25, abs=1e-9)
    assert r["threshold"] == pytest.approx(0.10, abs=1e-9)
    assert r["rule_runup"] == "runup_20d_above_max"
    assert _one(rows, "OK")["outcome"] == "taken"


def test_daily_entry_cap_reason_is_logged(monkeypatch):
    _flags(monkeypatch, entries=1)
    _log(monkeypatch)
    import data.paper_account_store as pas
    monkeypatch.setattr(pas.PaperAccountStore, "count_filled_buys_between", lambda self, sid, a, b: 0)
    broker, _ = _stack(monkeypatch)
    _go(pd.DataFrame([
        _row("TOP", "BUY", 0.05, 20.0, "Tech"),
        _row("LOW", "BUY", 0.01, 20.0, "Health"),
    ]))
    assert [o[0] for o in _orders(broker)] == ["TOP"]
    rows = _rows()
    assert _one(rows, "TOP")["outcome"] == "taken"
    low = _one(rows, "LOW")
    assert (low["outcome"], low["reason"]) == ("skipped", "daily_entry_cap")


def test_sector_cap_reason_is_logged(monkeypatch):
    _flags(monkeypatch, sector=1)
    _log(monkeypatch)
    broker, _ = _stack(monkeypatch)
    _go(pd.DataFrame([
        _row("TOP", "BUY", 0.05, 20.0, "Tech"),
        _row("LOW", "BUY", 0.01, 20.0, "Tech"),
    ]))
    assert [o[0] for o in _orders(broker)] == ["TOP"]
    low = _one(_rows(), "LOW")
    assert (low["outcome"], low["reason"]) == ("skipped", "sector_cap")
    assert low["rule_caps"] == "sector_cap"


def test_risk_gate_rejection_reason_names_the_check(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)
    broker, _ = _stack(monkeypatch, gate=_RejectSymbolsGate({"BAD"}))
    _go(pd.DataFrame([
        _row("BAD", "BUY", 0.05, 20.0, "Tech"),
        _row("GOOD", "BUY", 0.05, 20.0, "Health"),
    ]))
    rows = _rows()
    bad = _one(rows, "BAD")
    assert (bad["outcome"], bad["reason"]) == ("skipped", "risk_gate:test_gate")
    assert _one(rows, "GOOD")["outcome"] == "taken"


def test_gate_reason_helper_parses_message_and_falls_back():
    from types import SimpleNamespace
    r = SimpleNamespace(error_message="PRE-TRADE GATE [some_check]: nope",
                        status=SimpleNamespace(value="rejected"))
    assert main_orchestrator._gate_reason_from_result(r) == "risk_gate:some_check"
    r2 = SimpleNamespace(error_message="boom", status=SimpleNamespace(value="rejected"))
    assert main_orchestrator._gate_reason_from_result(r2) == "rejected:rejected"
    r3 = SimpleNamespace(error_message="Stale quote: quote is 993s old (max 900s)",
                         status=SimpleNamespace(value="rejected"))
    assert main_orchestrator._gate_reason_from_result(r3) == "stale_quote"


def test_may_persist_false_writes_nothing_and_orders_unchanged(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)
    df = pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")])
    broker, _ = _stack(monkeypatch)
    _go(df, may_persist=lambda: False)
    assert len(_orders(broker)) == 1
    assert _rows().empty


def test_no_may_persist_gate_writes_nothing_fail_closed(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)
    broker, _ = _stack(monkeypatch)
    _go(pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")]), may_persist=None)
    assert len(broker.submitted) == 1  # orders unchanged
    assert _rows().empty


def test_dry_run_writes_nothing(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)
    broker, _ = _stack(monkeypatch)
    _go(pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")]), dry_run=True)
    assert broker.submitted == []
    assert _rows().empty


def test_log_disabled_writes_nothing_and_orders_identical_on_vs_off(monkeypatch):
    _flags(monkeypatch)
    _filters(monkeypatch, runup=0.10)
    df = pd.DataFrame([
        _row("AAA", "BUY", 0.05, 20.0, "Tech", ROC_20=0.01),
        _row("HOT", "BUY", 0.04, 20.0, "Tech", ROC_20=0.50),
        _row("BBB", "BUY", 0.02, 5.0, "Health", ROC_20=0.02),
    ])
    placed = {}
    for enabled in (True, False):
        _log(monkeypatch, enabled)
        broker, _ = _stack(monkeypatch)
        _go(df)
        placed[enabled] = _orders(broker)
        if not enabled:
            assert len(_rows()) == 3  # only the enabled run wrote (3 candidates)
    assert placed[True] == placed[False]
    assert [o[0] for o in placed[True]] == ["AAA", "BBB"]


def test_log_disabled_writes_zero_rows(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch, False)
    broker, _ = _stack(monkeypatch)
    _go(pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")]))
    assert len(broker.submitted) == 1
    assert _rows().empty


def test_store_write_failure_is_non_fatal_and_orders_still_placed(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)

    def _boom(self, recorder):
        raise RuntimeError("db down")

    monkeypatch.setattr(EntryDecisionStore, "write_cycle", _boom)
    broker, _ = _stack(monkeypatch)
    _go(pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")]))  # must not raise
    assert len(broker.submitted) == 1


def test_kill_switch_return_still_flushes_rows_recorded_before_it(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)
    broker = MockBroker()
    _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=_make_ts_store(),
        kill_switch=_FakeKillSwitch(active=True),
    )
    _go(pd.DataFrame([
        _row("AAA", "BUY", 0.05, 20.0, "Tech"),
        _row("BBB", "BUY", 0.02, 5.0, "Health"),
    ]))
    assert broker.submitted == []
    rows = _rows()
    # The BUY that hit the kill switch AND the one the abort never reached.
    assert sorted(rows["symbol"]) == ["AAA", "BBB"]
    assert set(zip(rows["outcome"], rows["reason"])) == {("skipped", "kill_switch")}


def test_sell_intent_never_produces_a_row(monkeypatch):
    from tests.test_execute_broker_orders import _tagged_pos
    _flags(monkeypatch)
    _log(monkeypatch)
    pos = [_tagged_pos("HELD1", 10.0, main_orchestrator.PIPELINE_STRATEGY_ID)]
    broker, _ = _stack(monkeypatch, positions=pos)
    _go(pd.DataFrame([_row("HELD1", "RISK REDUCE", 0.0, 50.0, "Energy", 2.0)]))
    assert _orders(broker) == [("HELD1", OrderSide.SELL, 10.0)]
    assert _rows().empty


def test_kelly_target_is_raw_and_effective_weight_is_the_sized_weight(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)
    _stack(monkeypatch)
    _go(pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech", Regime_Multiplier=0.5)]))
    r = _one(_rows(), "AAA")
    assert r["kelly_target"] == pytest.approx(0.05, abs=1e-9)
    if "effective_weight" in r.index:
        assert r["effective_weight"] == pytest.approx(0.05, abs=1e-9)
    if "regime_multiplier" in r.index:
        assert r["regime_multiplier"] == pytest.approx(0.5, abs=1e-9)


def test_nan_and_missing_kelly_are_logged_as_unmeasured_not_zero(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)
    broker, _ = _stack(monkeypatch)
    _go(pd.DataFrame([
        _row("NANK", "BUY", float("nan"), 20.0, "Tech"),
        _row("NONEK", "BUY", None, 20.0, "Tech"),
        _row("ZERO", "BUY", 0.0, 20.0, "Tech"),
    ]))
    assert broker.submitted == []
    rows = _rows()
    for sym in ("NANK", "NONEK"):
        r = _one(rows, sym)
        assert (r["outcome"], r["reason"]) == ("skipped", "kelly_unmeasured")
        assert r["kelly_target"] is None or pd.isna(r["kelly_target"])
    z = _one(rows, "ZERO")
    assert (z["outcome"], z["reason"]) == ("skipped", "kelly_nonpositive")
    assert z["kelly_target"] == pytest.approx(0.0, abs=1e-12)


def test_rule_verdicts_are_computed_for_candidates_the_chain_never_gates(monkeypatch):
    # Kelly 0 with no probe never enters the live entry-rule chain; its
    # run-up verdict is still logged, so "rule passed" is never confused
    # with "rule never ran".
    _flags(monkeypatch)
    _filters(monkeypatch, runup=0.10)
    _log(monkeypatch)
    _stack(monkeypatch)
    _go(pd.DataFrame([
        _row("ZHOT", "BUY", 0.0, 20.0, "Tech", ROC_20=0.40),
        _row("ZOK", "BUY", 0.0, 20.0, "Tech", ROC_20=0.01),
    ]))
    rows = _rows()
    hot, ok = _one(rows, "ZHOT"), _one(rows, "ZOK")
    assert hot["reason"] == "kelly_nonpositive"
    assert hot["rule_runup"] == "runup_20d_above_max"
    assert ok["rule_runup"] is None or pd.isna(ok["rule_runup"])
    for r in (hot, ok):
        assert r["rule_caps"] == "off"  # caps are off in this test


def test_rules_the_log_did_not_compute_are_not_evaluated(monkeypatch):
    # A kill-switch abort logs names it never reached: their verdicts were
    # never computed, so they say so instead of NULL (= passed).
    _flags(monkeypatch, sector=2)
    _log(monkeypatch)
    broker = MockBroker()
    _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=_make_ts_store(),
        kill_switch=_FakeKillSwitch(active=True),
    )
    _go(pd.DataFrame([
        _row("AAA", "BUY", 0.05, 20.0, "Tech"),
        _row("BBB", "BUY", 0.02, 5.0, "Health"),
    ]))
    rows = _rows()
    aaa, bbb = _one(rows, "AAA"), _one(rows, "BBB")
    assert aaa["rule_caps"] is None or pd.isna(aaa["rule_caps"])  # evaluated: passed
    assert bbb["rule_caps"] == "not_evaluated"  # the abort came first


def test_queue_mode_cap_skip_at_submission_sets_rule_caps(monkeypatch):
    _flags(monkeypatch, sector=1, queue=True)
    _log(monkeypatch)
    broker, _ = _stack(monkeypatch)
    _go(pd.DataFrame([
        _row("TOP", "BUY", 0.05, 20.0, "Tech"),
        _row("LOW", "BUY", 0.01, 20.0, "Tech"),
    ]))
    assert [o[0] for o in _orders(broker)] == ["TOP"]
    low = _one(_rows(), "LOW")
    assert (low["outcome"], low["reason"]) == ("skipped", "sector_cap")
    assert low["rule_caps"] == "sector_cap"


def test_buy_error_before_submit_gets_an_error_row(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)
    broker, _ = _stack(monkeypatch)
    real = main_orchestrator._kelly_target_qty

    def _qty(w, equity, price):
        if price == 5.0:
            raise RuntimeError("sizing blew up")
        return real(w, equity, price)

    monkeypatch.setattr(main_orchestrator, "_kelly_target_qty", _qty)
    _go(pd.DataFrame([
        _row("AAA", "BUY", 0.05, 20.0, "Tech"),
        _row("BBB", "BUY", 0.02, 5.0, "Health"),
    ]))
    assert [o[0] for o in _orders(broker)] == ["AAA"]
    rows = _rows()
    assert _one(rows, "AAA")["outcome"] == "taken"
    b = _one(rows, "BBB")
    assert (b["outcome"], b["reason"]) == ("skipped", "order_error")
    assert "sizing blew up" in str(b["detail"])


def test_crash_mid_loop_logs_unreached_candidates_as_cycle_error(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)
    _stack(monkeypatch)
    bad = _row("BBB", "BUY", 0.02, 5.0, "Health")
    bad["Kelly Target"] = "not-a-number"  # float() raises outside the per-order try
    _go(pd.DataFrame([
        _row("AAA", "BUY", 0.05, 20.0, "Tech"),
        bad,
        _row("CCC", "BUY", 0.03, 8.0, "Energy"),
    ]))
    rows = _rows()
    assert sorted(rows["symbol"]) == ["AAA", "BBB", "CCC"]  # none silently missing
    for sym in ("BBB", "CCC"):
        r = _one(rows, sym)
        assert (r["outcome"], r["reason"]) == ("skipped", "cycle_error")


def test_cancelled_cycle_writes_no_partial_rows(monkeypatch):
    _flags(monkeypatch)
    _log(monkeypatch)
    broker, _ = _stack(monkeypatch)
    real = main_orchestrator._kelly_target_qty

    def _qty(w, equity, price):
        if price == 5.0:
            raise asyncio.CancelledError()
        return real(w, equity, price)

    monkeypatch.setattr(main_orchestrator, "_kelly_target_qty", _qty)
    with pytest.raises(asyncio.CancelledError):
        _go(pd.DataFrame([
            _row("AAA", "BUY", 0.05, 20.0, "Tech"),
            _row("BBB", "BUY", 0.02, 5.0, "Health"),
        ]))
    assert [o[0] for o in _orders(broker)] == ["AAA"]  # placed before the cancel
    assert _rows().empty


def test_unknown_record_fields_are_dropped_not_raised():
    from data.entry_decision_store import EntryDecisionRecorder
    from datetime import datetime, timezone
    rec = EntryDecisionRecorder("c", datetime.now(timezone.utc))
    main_orchestrator._record_entry_decision(
        rec, "xyz", "skipped", "test", {"Kelly Target": 0.1}, no_such_column=1.0,
    )
    assert len(rec) == 1


def test_paper_regime_veto_logs_one_regime_veto_row_and_only_for_sizable_new_buys(monkeypatch):
    """Stage 3 review: a BUY the paper regime veto withholds gets exactly one
    ``regime_veto:<x>`` decision row (S3's arms bind on it); a zero-Kelly BUY
    with no probe is still logged as kelly_nonpositive, not as a veto."""
    from dto_models import MacroEconomicDTO

    _flags(monkeypatch)
    _log(monkeypatch)
    s = main_orchestrator.settings
    monkeypatch.setattr(s, "HMM_REGIME_GATE_MODE", "size_down", raising=False)
    monkeypatch.setattr(s, "PAPER_PIPELINE_REGIME_VETO_ENABLED", True, raising=False)
    monkeypatch.setattr(s, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.7, raising=False)
    broker, _ = _stack(monkeypatch)
    macro = MacroEconomicDTO(
        yield_curve_10y_2y=0.42, high_yield_oas=3.1, inflation_rate=2.5,
        sahm_rule_indicator=0.13, vix_value=15.0, hmm_risk_on_probability=0.05,
    )
    asyncio.run(main_orchestrator._execute_broker_orders(
        pd.DataFrame([
            _row("VET", "BUY", 0.05, 20.0, "Tech"),
            _row("ZERO", "BUY", 0.0, 20.0, "Health"),
        ]),
        dry_run=False, may_persist=lambda: True, cycle_id="cyc-veto", macro_dto=macro,
    ))
    assert _orders(broker) == []
    rows = _rows()
    vet = _one(rows, "VET")
    assert vet["outcome"] == "skipped" and vet["reason"] == "regime_veto:hmm_regime"
    assert _one(rows, "ZERO")["reason"] == "kelly_nonpositive"
