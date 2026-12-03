"""Batch review 15: paper-sleeves routing findings (br15-012, -013, -014).

* 012: after the switch, a table READ that raises on the sleeves ledger must
  block entries for the cycle and let exits on main run, not fail the runner.
* 013: ``SleeveLedgers.ensure_marked`` must not re-run ``mark_switched`` every
  cycle once the marker exists (the in-process marker cache).
* 014: a failed income read is ``None`` (unknown), never ``{}``, and the
  rule-arm union treats it as a failed read.
"""
from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

import pytest

import execution.module_sleeves as ms
import execution.rule_arm_sleeves as ras
from execution import paper_sleeves_ledger as psl
from execution import sleeve_ledgers as slg
from settings import settings
from tests import test_paper_sleeves_ledger_forward_test as fwd_t
from tests import test_paper_sleeves_ledger_module as mod_t
from tests.test_paper_sleeves_ledger_forward_test import (  # noqa: F401 -- fixtures
    ledgers as fwd_ledgers,
)
from tests.test_strategy_forward_test import (  # noqa: F401 -- paper_env is a fixture
    _expected_orders,
    _yesterday_fill,
    paper_env,
)


@pytest.fixture
def mod_env(monkeypatch):
    """The module-sleeve test environment (its own ``paper_env``: the forward
    test's fixture of the same name is the one in scope here)."""
    from tests import test_module_sleeves as tms

    yield from tms.paper_env.__wrapped__(monkeypatch)


@pytest.fixture
def mod_ledgers(mod_env, monkeypatch, tmp_path):
    return mod_t.ledgers.__wrapped__(mod_env, monkeypatch, tmp_path)


_T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
_T1 = _T0 + timedelta(days=1)


def _boom(*_a: Any, **_k: Any):
    raise RuntimeError("database is locked")


# ---------------------------------------------------------------------------
# br15-012
# ---------------------------------------------------------------------------

def test_br15_012_forward_sleeves_read_failure_blocks_entries_but_main_exits_run(fwd_ledgers, monkeypatch):
    ledgers = fwd_ledgers
    sid, exp = next((s, e) for s, e in _expected_orders().items() if e > 0)
    target = exp * settings.FORWARD_TEST_SLEEVE_CASH / 500.0
    _yesterday_fill(ledgers["main"].store, client_order_id="legacy-1", symbol="SPY", side="buy",
                    qty=round(2 * target, 6), fill_price=500.0, strategy_id=sid)
    fwd_t._switch(monkeypatch)
    # The sleeves database opens but a read raises (locked / corrupt).
    monkeypatch.setattr(ledgers["sleeves"].store, "closed_trade_stats_by_strategy", _boom,
                        raising=False)
    report = fwd_t._run(ledgers["main"], ledgers["sleeves"])
    assert report.ran, report.reason
    assert report.ledger_mode == slg.MODE_ENTRIES_BLOCKED
    assert "sleeves ledger read failed" in (report.ledger_blocked_reason or "")
    # No entry on either ledger; the only order reduces the legacy sleeve on main.
    assert ledgers["sleeves"].submitted == []
    sent = ledgers["main"].submitted
    assert sent and all(i.side.value == "sell" and i.strategy_id == sid for i in sent), sent
    assert fwd_t._held(ledgers["sleeves"]) == {}


def test_br15_012_module_sleeves_read_failure_blocks_entries_but_main_exits_run(mod_ledgers, monkeypatch):
    ledgers = mod_ledgers
    mod_t._seed(ledgers)
    later = mod_t._after_switch(monkeypatch, 1)
    monkeypatch.setattr(ledgers["sleeves"].store, "open_position_entry_ts_by_strategy", _boom,
                        raising=False)
    monkeypatch.setattr(ledgers["sleeves"].store, "closed_trade_stats_by_strategy", _boom,
                        raising=False)
    scores = {"scores": {"graham_value": {"AAA": 0.9, "BBB": -0.5, "CCC": 0.8}}}
    n_seed = len(ledgers["main"].submitted)
    report = mod_t._run(ledgers["main"], scores=scores, now=later, output_dir=ledgers["out"],
                        sleeves_broker=ledgers["sleeves"])
    assert report.ran, report.reason
    assert report.ledger_mode == slg.MODE_ENTRIES_BLOCKED
    sent = ledgers["main"].submitted[n_seed:]
    assert sent and all(i.side.value == "sell" for i in sent)
    assert mod_t._held(ledgers["main"])[mod_t.SID] == {"AAA": 10.0}      # BBB (a leaver) sold
    assert ledgers["sleeves"].submitted == []                              # CCC bought nowhere
    assert "no sleeve entries" in (mod_t._row(report).get("skip") or "")


def test_br15_012_union_call_guarded_stops_reading_the_failed_ledger(fwd_ledgers, monkeypatch, caplog):
    fwd_t._switch(monkeypatch)
    main, sleeves = fwd_ledgers["main"], fwd_ledgers["sleeves"]
    led = asyncio.run(slg.resolve(fwd_t.NOW, main_broker=main, sleeves_broker=sleeves))
    assert led.routed
    monkeypatch.setattr(sleeves.store, "strategies_with_orders_between", _boom, raising=False)
    with caplog.at_level(logging.WARNING, logger="execution.sleeve_ledgers"):
        got = led.union_call_guarded("strategies_with_orders_between", ["x"], _T0, _T1)
    assert got == set() or got == [] or not got
    assert led.mode == slg.MODE_ENTRIES_BLOCKED and not led.entries_allowed
    assert [lg for lg, _ in led.stores()] == [slg.MAIN]
    assert any("read failed" in r.getMessage() for r in caplog.records)


def test_br15_012_main_failure_still_raises(fwd_ledgers, monkeypatch):
    fwd_t._switch(monkeypatch)
    main, sleeves = fwd_ledgers["main"], fwd_ledgers["sleeves"]
    led = asyncio.run(slg.resolve(fwd_t.NOW, main_broker=main, sleeves_broker=sleeves))
    monkeypatch.setattr(main.store, "strategies_with_orders_between", _boom, raising=False)
    with pytest.raises(RuntimeError):
        led.union_call_guarded("strategies_with_orders_between", ["x"], _T0, _T1)


# ---------------------------------------------------------------------------
# br15-013
# ---------------------------------------------------------------------------

def test_br15_013_ensure_marked_skips_mark_switched_once_a_marker_exists(fwd_ledgers, monkeypatch):
    fwd_t._switch(monkeypatch)
    main, sleeves = fwd_ledgers["main"], fwd_ledgers["sleeves"]
    led = asyncio.run(slg.resolve(fwd_t.NOW, main_broker=main, sleeves_broker=sleeves))
    assert led.moved_reason == psl.MOVED_BY_DATE and led.marker is None
    first = led.ensure_marked()
    assert first is not None                       # recorded once

    calls = []
    real = psl.mark_switched
    monkeypatch.setattr(psl, "mark_switched", lambda *a, **k: calls.append(1) or real(*a, **k))
    # A later cycle: fresh ledgers object, reason "date" again, marker not loaded.
    led2 = asyncio.run(slg.resolve(fwd_t.NOW, main_broker=main, sleeves_broker=sleeves))
    assert led2.marker is None
    assert led2.ensure_marked() == first
    assert led2.marker == first
    assert calls == []


def test_br15_013_no_marker_on_dry_run_or_when_persist_is_refused(fwd_ledgers, monkeypatch):
    fwd_t._switch(monkeypatch)
    main, sleeves = fwd_ledgers["main"], fwd_ledgers["sleeves"]
    dry = asyncio.run(slg.resolve(fwd_t.NOW, main_broker=main, sleeves_broker=sleeves, dry_run=True))
    assert dry.ensure_marked() is None
    led = asyncio.run(slg.resolve(fwd_t.NOW, main_broker=main, sleeves_broker=sleeves))
    assert led.ensure_marked(lambda: False) is None
    assert psl.switch_marker(engine=main.store.engine) is None


# ---------------------------------------------------------------------------
# br15-014
# ---------------------------------------------------------------------------

class _FakeLed:
    def __init__(self, names):
        self._names = names

    def stores(self):
        return [(n, object()) for n in self._names]


def _state(income):
    return {"stats": {}, "buys_today": {}, "cooldown": {}, "entry_fees": {}, "fees_by_pos": {},
            "income": income, "indicators": {}, "sleeve_open_ts": {}, "main_open_ts": {},
            "no_row": {}}


def test_br15_014_one_ledger_income_failure_makes_the_union_income_none(monkeypatch, tmp_path):
    states = iter([_state({"s1": 5.0}), _state(None)])
    monkeypatch.setattr(ras, "_read_cycle_state", lambda *a, **k: next(states))
    out = ras._read_cycle_state_union(_FakeLed([slg.MAIN, slg.SLEEVES]), ["s1"], [], None, None,
                                      None, tmp_path / "nr.json")
    assert out["income"] is None                    # not main's dict alone
    assert out["stats"] == {}


def test_br15_014_read_cycle_state_marks_a_failed_income_read_none(monkeypatch, tmp_path):
    class _Store:
        def corporate_action_income_by_strategy(self, *_a, **_k):
            raise RuntimeError("locked")

    day0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    out = ras._read_cycle_state(_Store(), ["s1"], [], day0, day0 + timedelta(days=1), None,
                                tmp_path / "nr.json")
    assert out["income"] is None
