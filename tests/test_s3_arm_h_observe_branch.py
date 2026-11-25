"""tests/test_s3_arm_h_observe_branch.py

S3 arm H observe branch of ``_execute_broker_orders`` (live blackout 0, arm H
observing at ``rule_studies.earnings_observation_days()``): the feed-off
warning, the verdict logged when the earnings read cannot even start, and the
entry-control pause when live's own blackout is set.
"""
from __future__ import annotations

import pandas as pd

import execution.rule_studies as rs
import main_orchestrator
from execution import paper_entry_rules as rules
from tests.test_entry_decision_orchestrator_hooks import _go as _go_live
from tests.test_entry_decision_orchestrator_hooks import _log, _one, _rows
from tests.test_paper_entry_rules import _earnings, _filters, _flags, _row, _stack, _warning_args


def _run(monkeypatch, *, fmp=True):
    _flags(monkeypatch)
    _filters(monkeypatch, blackout=0, fmp=fmp)
    _log(monkeypatch)
    broker, tel = _stack(monkeypatch)
    _go_live(pd.DataFrame([_row("ERN", "BUY", 0.05, 10.0), _row("OK", "BUY", 0.04, 10.0)]))
    return broker, tel


def _feed_warnings(tel):
    return [a for a in _warning_args(tel)
            if "Observed earnings blackout" in str(a[0]) and "FMP_EARNINGS_ENABLED" in str(a[0])]


def test_observe_branch_warns_when_the_earnings_feed_is_off(monkeypatch):
    _earnings(monkeypatch, {})
    broker, tel = _run(monkeypatch, fmp=False)
    hits = _feed_warnings(tel)
    assert len(hits) == 1 and rules.SKIP_EARNINGS_DATE_UNAVAILABLE in hits[0]
    assert sorted(o.symbol for o in broker.submitted) == ["ERN", "OK"]  # live unaffected


def test_observe_branch_no_warning_when_the_feed_is_on(monkeypatch):
    _earnings(monkeypatch, {})
    _, tel = _run(monkeypatch, fmp=True)
    assert _feed_warnings(tel) == []


def test_observe_branch_historical_store_import_failure_logs_date_unavailable(monkeypatch):
    import data.historical_store as hs

    def _boom(self, *a, **k):
        raise RuntimeError("cannot open earnings store")

    monkeypatch.setattr(hs.HistoricalStore, "__init__", _boom)
    broker, _ = _run(monkeypatch)
    assert sorted(o.symbol for o in broker.submitted) == ["ERN", "OK"]  # live BUYs unaffected
    rows = _rows()
    for sym in ("ERN", "OK"):
        assert _one(rows, sym)["rule_earnings"] == rules.SKIP_EARNINGS_DATE_UNAVAILABLE


def test_observe_branch_import_error_logs_date_unavailable(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def _fake(name, *a, **k):
        if name == "data.historical_store":
            raise ImportError("no historical store")
        return real_import(name, *a, **k)

    _flags(monkeypatch)
    _filters(monkeypatch, blackout=0)
    _log(monkeypatch)
    broker, _ = _stack(monkeypatch)
    monkeypatch.setattr(builtins, "__import__", _fake)
    _go_live(pd.DataFrame([_row("ERN", "BUY", 0.05, 10.0), _row("OK", "BUY", 0.04, 10.0)]))
    monkeypatch.setattr(builtins, "__import__", real_import)
    assert sorted(o.symbol for o in broker.submitted) == ["ERN", "OK"]
    for sym in ("ERN", "OK"):
        assert _one(_rows(), sym)["rule_earnings"] == rules.SKIP_EARNINGS_DATE_UNAVAILABLE


def test_live_blackout_set_pauses_s3_instead_of_arm_h_using_the_live_window(monkeypatch):
    s3 = rs.get_study("s3_entry_rules")
    prof = s3.entry_profiles[s3.control_arm]
    s = main_orchestrator.settings
    monkeypatch.setattr(s, "ENTRY_DECISION_LOG_ENABLED", True, raising=False)
    for field, attr in rs.ENTRY_CONTROL_SETTINGS:
        if field == rs.PAPER_REGIME_FLOOR_KEY:
            continue
        want = getattr(prof, attr)
        monkeypatch.setattr(s, field, 0 if want is None else want, raising=False)
    monkeypatch.setattr(s, s3.control_setting, s3.control_value, raising=False)
    for name, want in s3.baseline_settings.items():
        monkeypatch.setattr(s, name, want, raising=False)
    monkeypatch.setattr(s, "PAPER_PIPELINE_SKIP_REGIME_GATES", True, raising=False)
    monkeypatch.setattr(s, "HMM_REGIME_GATE_MODE", "size_down", raising=False)
    monkeypatch.setattr(s, "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", 0, raising=False)
    assert rs.pause_reason(s3, s) is None  # the fixture is a clean baseline
    monkeypatch.setattr(s, "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", 3, raising=False)
    reason = rs.pause_reason(s3, s)
    assert reason is not None
    assert reason.startswith(f"{rs.PAUSE_ENTRY_CONTROL_MISMATCH}:PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=3")
