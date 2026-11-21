"""main_orchestrator wiring for RISK_GATE_VALIDATION_OWNER_ENABLED.

Flag off: the risk context gets no validation data and the resolver is never
called (today's exact order list). Flag on: the live config's verdict is
resolved once per cycle; a failing (or erroring) verdict withholds every
main_pipeline BUY while exits still submit; a passing one changes nothing.
"""

from __future__ import annotations

import pandas as pd
import pytest

import main_orchestrator
from execution import validation_owner as vo
from execution.broker_base import OrderSide
from execution.risk_gate import PreTradeRiskGate
from tests.test_paper_entry_rules import (
    _GOLDEN_ROWS,
    _entry_indicators,
    _flags,
    _golden_positions,
    _held,
    _orders,
    _run,
    _stack,
    _stop_rows,
)

PIPE = main_orchestrator.PIPELINE_STRATEGY_ID

# Inline path, dashboard row order (tests/test_paper_entry_rules.py golden, no probe row).
GOLDEN = [
    ("ZZZ", OrderSide.BUY, 200.0),
    ("HELD1", OrderSide.SELL, 10.0),
    ("AAA", OrderSide.BUY, 250.0),
    ("MMM", OrderSide.BUY, 112.5),
    ("BBB", OrderSide.BUY, 200.0),
]


class _MinimumValidationOnlyGate:
    """Runs ONLY the real minimum_validation check, so these tests see exactly
    what the validation context does to each intent."""

    def __init__(self):
        self.contexts = []
        self._real = PreTradeRiskGate()

    def run_all(self, intent, context, **_kw):
        self.contexts.append(dict(context.validation_reports))
        r = self._real.minimum_validation_check(intent, context)
        return r.passed, ([] if r.passed else [r])


def _verdict(deployable, reason="test verdict"):
    return vo.ValidationVerdict(PIPE, deployable, reason, "paper_rules_family", "V0")


def _flag(monkeypatch, on):
    monkeypatch.setattr(main_orchestrator.settings, "RISK_GATE_VALIDATION_OWNER_ENABLED", on, raising=False)


def _resolver(monkeypatch, result):
    calls = []

    def fake(strategy_id, **kw):
        calls.append(strategy_id)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(vo, "resolve_validation", fake)
    return calls


def test_flag_off_never_resolves_and_submits_the_old_list(monkeypatch):
    _flags(monkeypatch)
    _flag(monkeypatch, False)
    calls = _resolver(monkeypatch, RuntimeError("must not be called"))
    gate = _MinimumValidationOnlyGate()
    broker, _ = _stack(monkeypatch, positions=_golden_positions(), gate=gate)
    _run(pd.DataFrame(_GOLDEN_ROWS))
    assert _orders(broker) == GOLDEN
    assert calls == []
    assert all(ctx == {} for ctx in gate.contexts)


def test_flag_on_passing_verdict_submits_the_old_list(monkeypatch):
    _flags(monkeypatch)
    _flag(monkeypatch, True)
    calls = _resolver(monkeypatch, _verdict(True))
    gate = _MinimumValidationOnlyGate()
    broker, tel = _stack(monkeypatch, positions=_golden_positions(), gate=gate)
    _run(pd.DataFrame(_GOLDEN_ROWS))
    assert _orders(broker) == GOLDEN
    assert calls == [PIPE]  # once per cycle, not per row
    assert all(ctx == {PIPE: True} for ctx in gate.contexts)


@pytest.mark.parametrize("result", [_verdict(False, "V0 fails on its own"), _verdict(None), RuntimeError("boom")])
def test_flag_on_non_pass_withholds_buys_but_exits_run(monkeypatch, result):
    _flags(monkeypatch)
    _flag(monkeypatch, True)
    _resolver(monkeypatch, result)
    broker, tel = _stack(monkeypatch, positions=_golden_positions(), gate=_MinimumValidationOnlyGate())
    _run(pd.DataFrame(_GOLDEN_ROWS))
    assert _orders(broker) == [("HELD1", OrderSide.SELL, 10.0)]
    warned = " ".join(str(c.args[0]) % c.args[1:] for c in tel.warning.call_args_list if c.args)
    assert "BUYs withheld" in warned


def test_flag_on_failing_verdict_still_runs_the_atr_stop(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    _flag(monkeypatch, True)
    _resolver(monkeypatch, _verdict(False))
    _entry_indicators(monkeypatch, dict(STP=None))
    broker, _ = _stack(monkeypatch, positions=_held(), gate=_MinimumValidationOnlyGate())
    _run(_stop_rows(89.0))
    assert _orders(broker) == [("STP", OrderSide.SELL, 12.0)]


def test_helper_maps_only_an_explicit_true(monkeypatch):
    _flag(monkeypatch, True)
    for verdict, expected in ((_verdict(True), True), (_verdict(False), False), (_verdict(None), False)):
        _resolver(monkeypatch, verdict)
        assert main_orchestrator._pipeline_validation_reports() == {PIPE: expected}


def test_helper_off_is_empty(monkeypatch):
    _flag(monkeypatch, False)
    assert main_orchestrator._pipeline_validation_reports() == {}


def test_helper_end_to_end_with_no_report_fails_closed(monkeypatch, tmp_path):
    # The real resolver against an empty reports dir: no file -> BUYs withheld.
    _flag(monkeypatch, True)
    real = vo.resolve_validation
    monkeypatch.setattr(vo, "resolve_validation",
                        lambda sid, **kw: real(sid, reports_dir=tmp_path, **kw))
    assert main_orchestrator._pipeline_validation_reports() == {PIPE: False}

