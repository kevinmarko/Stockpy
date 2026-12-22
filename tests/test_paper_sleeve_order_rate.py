"""The forward-test, module and rule-arm paper sleeves pace their orders at
``PAPER_SLEEVES_MAX_ORDER_RATE_PER_MIN``, not main_pipeline's
``MAX_ORDER_RATE_PER_MIN`` (10): at 10 a minute a 24-order rule-arm cycle
spent about 110 s of its ~124 s waiting (2026-12-21)."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from execution import sleeve_ledgers as slg
from settings import Settings, settings
from settings_keysets import DANGEROUS_KEYS
from shared.env_io import ALLOWED_KEYS
from tests.test_rule_arm_sleeves import (  # noqa: F401 -- fixtures
    PRICES,
    _FakeBroker,
    _run,
    paper_env,
    wall,
)

KEY = "PAPER_SLEEVES_MAX_ORDER_RATE_PER_MIN"
RUNNERS = ("forward_test_sleeves", "module_sleeves", "rule_arm_sleeves")


def test_default_is_sixty_and_gui_editable_but_not_dangerous():
    assert Settings.model_fields[KEY].default == 60
    assert KEY in ALLOWED_KEYS
    assert KEY not in DANGEROUS_KEYS


def _sleeps(monkeypatch) -> list:
    """Record the pacer's waits instead of sleeping."""
    waits: list = []

    async def _sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr("asyncio.sleep", _sleep)
    return waits


def _filled(report) -> list:
    return [o for s in report.sleeves for o in s["orders"] if o["status"] == "filled"]


def test_rule_arm_orders_are_not_held_to_the_main_account_rate(paper_env, monkeypatch):
    monkeypatch.setattr(settings, "MAX_ORDER_RATE_PER_MIN", 2)
    monkeypatch.setattr(settings, KEY, 600)
    waits = _sleeps(monkeypatch)
    report = _run(_FakeBroker(PRICES), pacer=None)  # None: the runner builds its own
    orders = [o for s in report.sleeves for o in s["orders"]]
    assert len(orders) > 2
    assert len(_filled(report)) == len(orders), orders  # no max_order_rate refusal
    assert waits == []


def test_rule_arm_orders_are_paced_at_the_sleeve_rate(paper_env, monkeypatch):
    monkeypatch.setattr(settings, "MAX_ORDER_RATE_PER_MIN", 1000)
    monkeypatch.setattr(settings, KEY, 3)
    waits = _sleeps(monkeypatch)
    _run(_FakeBroker(PRICES), pacer=None)
    assert waits and max(waits) > 30


def test_routed_ledger_gates_use_the_sleeve_rate(monkeypatch):
    monkeypatch.setattr(settings, "MAX_ORDER_RATE_PER_MIN", 10)
    monkeypatch.setattr(settings, KEY, 45)
    led = slg.SleeveLedgers(main=object(), sleeves=object(), mode=slg.MODE_ROUTED)
    for ledger in (slg.MAIN, slg.SLEEVES):
        om = led.order_manager(ledger, risk_skip=frozenset())
        assert om._risk_gate.max_order_rate_per_min == 45


@pytest.mark.parametrize("module", RUNNERS)
def test_no_sleeve_runner_paces_at_the_main_account_rate(module):
    src = (Path(__file__).resolve().parents[1] / "execution" / f"{module}.py").read_text(encoding="utf-8")
    calls = [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Call)]
    gates = [c for c in calls if getattr(c.func, "id", None) == "PreTradeRiskGate"]
    pacers = [c for c in calls if getattr(c.func, "id", None) == "RateWindowPacer"]
    assert gates and pacers
    for c in gates:
        assert "max_order_rate_per_min" in {k.arg for k in c.keywords}
    for c in pacers:
        assert ast.unparse(c.args[0]) == "slg.sleeve_order_rate()"
