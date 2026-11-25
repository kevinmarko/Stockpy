"""tests/test_paper_partial_exit_followthrough.py

Paper volume-aware fills (branch ``paper-volume-aware-fills``): the FMP paper
broker fills an order above its ADV participation cap only up to the cap
(``OrderStatus.PARTIALLY_FILLED``, ``filled_qty`` = the capped amount), books
just that part and cancels the rest. A SELL that was meant to close a position
can therefore leave a residual open position.

These tests pin, for each exit path, what the NEXT cycle does with that
residual: the closer must recompute the sell from the CURRENT position and
send exactly the remainder (while its exit condition still holds) -- not the
original quantity, and not nothing.

Paths:
1. main_pipeline signal exit (``main_orchestrator._execute_broker_orders``,
   ``EXIT_SIGNALS`` row, sell qty = ``abs(open_symbols[symbol])``);
2. main_pipeline protective ATR stop (``PAPER_PIPELINE_ATR_STOP_MULTIPLE``);
3. forward-test sleeves (``execution/forward_test_sleeves.run_forward_tests``,
   target-based rebalance; once-per-session memo ``traded_today``);
4. module sleeves (``execution/module_sleeves.run_module_sleeves``, a name
   that left the top-K, frozen per-session selection);
5. rule-arm sleeves (``execution/rule_arm_sleeves.run_rule_arm_sleeves``,
   signal exit re-evaluated every cycle).

Each test uses a fake broker whose FIRST SELL of a (strategy, symbol) fills a
quarter of the order as PARTIALLY_FILLED (the position keeps the rest) and
fills every later order in full. The runners' own test harnesses supply the
brokers/ledgers, rows and settings; nothing here touches production code.
Fully offline.
"""
from __future__ import annotations

import asyncio
import dataclasses
import math
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import main_orchestrator
from execution.broker_base import OrderResult, OrderSide, OrderStatus
from settings import settings
from tests import test_execute_broker_orders as pipe_t
from tests import test_module_sleeves as mod_t
from tests import test_rule_arm_sleeves as ra_t
from tests import test_strategy_forward_test as fwd_t

PID = main_orchestrator.PIPELINE_STRATEGY_ID
PARTIAL_FRACTION = 0.25


def _capped(qty: float) -> float:
    """The participation-capped part of ``qty`` (truncated to 1e-6 shares)."""
    return math.trunc(qty * PARTIAL_FRACTION * 1e6) / 1e6


def _mark_partial_in_ledger(broker, client_order_id, ordered_qty):
    """Make a ledger-backed harness broker's row look like the real
    FMPPaperBroker's capped fill: status partially_filled, qty = ordered."""
    store = getattr(broker, "store", None)
    if store is None or not client_order_id:
        return
    from data.paper_account_store import PaperOrder
    from db_config import session_scope

    with session_scope(store.Session) as session:
        po = session.query(PaperOrder).filter_by(client_order_id=client_order_id).first()
        if po is not None:
            po.status = OrderStatus.PARTIALLY_FILLED.value
            po.qty = ordered_qty


def _partial_first_sell(base_cls):
    """A subclass of a harness ledger broker whose first SELL per
    (strategy_id, symbol) fills only ``_capped(qty)`` and reports
    PARTIALLY_FILLED (the rest is cancelled, the ledger keeps the residual);
    every later order goes through the harness broker unchanged."""

    class _PartialFirstSell(base_cls):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.partialled: set = set()
            self.sells: list[tuple[str, str, float]] = []

        async def submit_order(self, intent):
            if intent.side is OrderSide.SELL:
                self.sells.append((intent.strategy_id, intent.symbol, float(intent.qty)))
                key = (intent.strategy_id, intent.symbol)
                if key not in self.partialled:
                    self.partialled.add(key)
                    fill = _capped(float(intent.qty))
                    res = await super().submit_order(dataclasses.replace(intent, qty=fill))
                    self.submitted[-1] = intent  # record what the runner ordered
                    assert res.status is OrderStatus.FILLED, res
                    _mark_partial_in_ledger(self, res.client_order_id, float(intent.qty))
                    return OrderResult(res.client_order_id, res.broker_order_id,
                                       OrderStatus.PARTIALLY_FILLED, filled_qty=fill,
                                       filled_avg_price=res.filled_avg_price)
            return await super().submit_order(intent)

    _PartialFirstSell.__name__ = f"PartialFirstSell{base_cls.__name__}"
    return _PartialFirstSell


# ===========================================================================
# 1 + 2. main_pipeline (_execute_broker_orders)
# ===========================================================================

class _PipelinePartialBroker(pipe_t.MockBroker):
    """MockBroker (a BrokerBase) with a live in-memory book: a SELL reduces
    the position by what filled; the first SELL per symbol is capped."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.partialled: set = set()

    async def submit_order(self, intent):
        self.submitted.append(intent)
        qty = float(intent.qty)
        partial = intent.side is OrderSide.SELL and intent.symbol not in self.partialled
        if partial:
            self.partialled.add(intent.symbol)
            filled = _capped(qty)
        else:
            filled = qty
        if intent.side is OrderSide.SELL:
            new = []
            for p in self._positions:
                if p.symbol == intent.symbol and p.strategy_id == intent.strategy_id:
                    left = p.qty - filled
                    if left > 1e-9:
                        new.append(dataclasses.replace(p, qty=left, market_value=left * 100.0))
                    continue
                new.append(p)
            self._positions = new
        return OrderResult(
            client_order_id=intent.client_order_id or "",
            broker_order_id=f"mock-{len(self.submitted)}",
            status=OrderStatus.PARTIALLY_FILLED if partial else OrderStatus.FILLED,
            filled_qty=filled, filled_avg_price=100.0,
        )

    def held(self, symbol: str) -> float:
        return sum(p.qty for p in self._positions if p.symbol == symbol and p.strategy_id == PID)


def _pipeline_sells(broker, symbol: str) -> list[float]:
    return [float(i.qty) for i in broker.submitted
            if i.symbol == symbol and i.side is OrderSide.SELL]


def _pipeline_stack(monkeypatch, broker, *, atr_multiple: float = 0.0) -> None:
    pipe_t._install_fmp_paper_stack(
        monkeypatch, broker=broker, ts_store=pipe_t._make_ts_store(), market_open=True)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.0, raising=False)
    for key in ("PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
                "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS"):
        monkeypatch.setattr(settings, key, 0, raising=False)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_RUNUP_20D", 0.0, raising=False)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", atr_multiple, raising=False)


def _pipeline_cycle(rows) -> None:
    asyncio.run(main_orchestrator._execute_broker_orders(pipe_t._df(rows), dry_run=False))


def test_pipeline_signal_exit_resends_the_residual_next_cycle(monkeypatch):
    assert "RISK REDUCE" in main_orchestrator.EXIT_SIGNALS
    broker = _PipelinePartialBroker(positions=[pipe_t._tagged_pos("AGNC", 100.0, PID)])
    _pipeline_stack(monkeypatch, broker)
    rows = [{"Symbol": "AGNC", "Action Signal": "RISK REDUCE", "Kelly Target": 0.0, "Price": 10.0}]

    _pipeline_cycle(rows)
    assert _pipeline_sells(broker, "AGNC") == [100.0]
    assert broker.held("AGNC") == pytest.approx(75.0)  # 25 filled, 75 left open

    # Next cycle, same exit signal: exactly the residual, from the live book.
    _pipeline_cycle(rows)
    assert _pipeline_sells(broker, "AGNC") == [100.0, pytest.approx(75.0)]
    assert broker.held("AGNC") == 0.0

    # Closed: a third cycle with the same signal sends nothing more.
    _pipeline_cycle(rows)
    assert len(_pipeline_sells(broker, "AGNC")) == 2


def test_pipeline_atr_stop_resends_the_residual_next_cycle(monkeypatch):
    # Entry 100 (the position's avg_entry_price), ATR 2, multiple 2 -> stop 96;
    # price 95 with a HOLD signal: the protective stop fires, not a signal exit.
    broker = _PipelinePartialBroker(positions=[pipe_t._tagged_pos("SPY", 40.0, PID)])
    _pipeline_stack(monkeypatch, broker, atr_multiple=2.0)
    rows = [{"Symbol": "SPY", "Action Signal": "HOLD", "Kelly Target": 0.0, "Price": 95.0,
             "ATR": 2.0}]

    _pipeline_cycle(rows)
    (first,) = broker.submitted
    assert first.side is OrderSide.SELL and first.qty == pytest.approx(40.0)
    assert first.decision_context.get("close_reason") == "stop_atr"
    assert broker.held("SPY") == pytest.approx(30.0)

    # Price still below the stop next cycle: the stop re-fires for the
    # residual. ``stops_sent`` is a per-call local, so it does not suppress it.
    _pipeline_cycle(rows)
    assert _pipeline_sells(broker, "SPY") == [40.0, pytest.approx(30.0)]
    assert broker.submitted[-1].decision_context.get("close_reason") == "stop_atr"
    assert broker.held("SPY") == 0.0


def test_pipeline_signal_exit_residual_waits_for_the_signal(monkeypatch):
    """The signal exit is purely signal-driven: if the next row no longer
    carries an exit signal (and no stop fires), the residual is held."""
    broker = _PipelinePartialBroker(positions=[pipe_t._tagged_pos("AGNC", 100.0, PID)])
    _pipeline_stack(monkeypatch, broker)
    _pipeline_cycle([{"Symbol": "AGNC", "Action Signal": "RISK REDUCE", "Kelly Target": 0.0,
                      "Price": 10.0}])
    _pipeline_cycle([{"Symbol": "AGNC", "Action Signal": "HOLD", "Kelly Target": 0.0,
                      "Price": 10.0}])
    assert _pipeline_sells(broker, "AGNC") == [100.0]
    assert broker.held("AGNC") == pytest.approx(75.0)


# ===========================================================================
# 3. forward-test sleeves (run_forward_tests)
# ===========================================================================

FWD_NEXT = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)  # Tue 10:00 ET, next session
FwdBroker = _partial_first_sell(fwd_t._FakeBroker)


def _freeze_paper_store(monkeypatch, when: datetime) -> None:
    import data.paper_account_store as pas

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return when if tz is not None else when.replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return when.replace(tzinfo=None)

    monkeypatch.setattr(pas, "datetime", _Frozen)


@pytest.fixture
def fwd_env(monkeypatch):
    """tests/test_strategy_forward_test.py's ``paper_env``, plus one sleeve
    whose target is flat (exposure 0) so its plan is a full close."""
    for name, value in {
        "FORWARD_TEST_ENABLED": True, "ADVISORY_ONLY": False, "PAPER_TRADING": True,
        "FORWARD_TEST_SLEEVE_CASH": 2000.0, "FORWARD_TEST_MAX_ACCOUNT_FRACTION": 0.30,
        "FORWARD_TEST_REBALANCE_BAND": 0.10, "MAX_ORDER_RATE_PER_MIN": 100,
        "RISK_GATE_ENFORCE_MARKET_HOURS": True,
    }.items():
        monkeypatch.setattr(settings, name, value, raising=False)
    monkeypatch.setattr("execution.broker_selection.resolve_broker_backend", lambda: "fmp_paper")
    monkeypatch.setattr("execution.kill_switch.GlobalKillSwitch.is_active",
                        lambda self, *a, **k: False, raising=False)
    _freeze_paper_store(monkeypatch, fwd_t.NOW)
    fwd_t.fwd._TOPUP_CACHE.clear()
    sid = fwd_t.fwd.all_sleeve_ids()[0]
    monkeypatch.setattr(
        fwd_t.fwd, "target_exposures",
        lambda closes, **k: [fwd_t.fwd.SleeveTarget(sid, "test", "flat", 0.0, "2026-11-20")])
    yield sid
    fwd_t.fwd._TOPUP_CACHE.clear()


def _fwd_run(broker, now):
    spy = fwd_t._spy(end="2026-11-20")
    return asyncio.run(fwd_t.fwd.run_forward_tests(
        bars_by_symbol={"SPY": pd.DataFrame({"Close": spy})}, macro_dto=fwd_t._macro(),
        now=now, broker=broker, fetch_history=None, market_open=lambda _n: True))


def _fwd_setup(sid):
    broker = FwdBroker()
    # A long from an earlier session; today's flat target closes it.
    fwd_t._yesterday_fill(broker.store, client_order_id="seed", symbol="SPY", side="buy",
                          qty=4.0, fill_price=500.0, strategy_id=sid)
    r1 = _fwd_run(broker, fwd_t.NOW)
    assert r1.ran, r1.reason
    assert broker.sells == [(sid, "SPY", 4.0)]
    assert {p.strategy_id: p.qty for p in broker.store.get_open_positions()}[sid] == \
        pytest.approx(3.0)
    return broker


def test_forward_test_resends_the_residual_in_the_same_session(fwd_env):
    """A sleeve whose close the participation cap cut short this session may
    finish it this session (run_forward_tests' capped_today carve-out), sized
    from the CURRENT position: exactly the residual."""
    sid = fwd_env
    broker = _fwd_setup(sid)
    r2 = _fwd_run(broker, fwd_t.NOW + timedelta(minutes=5))
    assert broker.sells[1:] == [(sid, "SPY", pytest.approx(3.0))]
    row = next(s for s in r2.sleeves if s["strategy_id"] == sid)
    assert row["skip"] == "retry: remainder of a capped order this session"
    assert sid not in {p.strategy_id for p in broker.store.get_open_positions()}


def test_forward_test_once_per_session_still_holds_after_a_full_fill(fwd_env):
    """Without a capped order, the once-per-session rule is unchanged."""
    sid = fwd_env
    broker = fwd_t._FakeBroker()
    fwd_t._yesterday_fill(broker.store, client_order_id="seed", symbol="SPY", side="buy",
                          qty=4.0, fill_price=500.0, strategy_id=sid)
    _fwd_run(broker, fwd_t.NOW)
    broker.store.apply_fill("extra", "SPY", "buy", 1.0, 500.0, strategy_id=sid)
    r2 = _fwd_run(broker, fwd_t.NOW + timedelta(minutes=5))
    row = next(s for s in r2.sleeves if s["strategy_id"] == sid)
    assert row["skip"] == "already traded this session" and row["orders"] == []


def test_forward_test_resends_the_residual_next_session(fwd_env, monkeypatch):
    sid = fwd_env
    broker = _fwd_setup(sid)
    _freeze_paper_store(monkeypatch, FWD_NEXT)
    r2 = _fwd_run(broker, FWD_NEXT)
    assert r2.ran, r2.reason
    assert broker.sells[1:] == [(sid, "SPY", pytest.approx(3.0))]
    assert sid not in {p.strategy_id for p in broker.store.get_open_positions()}


# ===========================================================================
# 4. module sleeves (run_module_sleeves)
# ===========================================================================

ModBroker = _partial_first_sell(mod_t._FakeBroker)
MOD_SID = "module/graham_value"


@pytest.fixture
def mod_env(monkeypatch):
    """tests/test_module_sleeves.py's ``paper_env``."""
    for name, value in {
        "MODULE_SLEEVES_ENABLED": True, "ADVISORY_ONLY": False, "PAPER_TRADING": True,
        "MODULE_SLEEVE_TOP_K": 2, "MODULE_SLEEVE_CASH": 1000.0, "MODULE_SLEEVE_MAX_HOLD_DAYS": 10,
        "MODULE_SLEEVE_MAX_ACCOUNT_FRACTION": 0.40, "FORWARD_TEST_SKIP_REGIME_GATES": True,
        "MAX_ORDER_RATE_PER_MIN": 100, "RISK_GATE_ENFORCE_MARKET_HOURS": True,
    }.items():
        monkeypatch.setattr(settings, name, value, raising=False)
    monkeypatch.setattr("execution.broker_selection.resolve_broker_backend", lambda: "fmp_paper")
    monkeypatch.setattr("execution.kill_switch.GlobalKillSwitch.is_active",
                        lambda self, *a, **k: False, raising=False)
    _freeze_paper_store(monkeypatch, mod_t.NOW)
    yield


def test_module_sleeve_resends_the_residual_of_a_top_k_leaver(mod_env, tmp_path):
    broker = ModBroker(mod_t.QUOTES)
    # Held CCC; this session's graham_value scores put CCC (-0.2) out of the top 2.
    assert broker.store.apply_fill(client_order_id="seed-ccc", symbol="CCC", side="buy",
                                   qty=40.0, fill_price=25.0, strategy_id=MOD_SID)
    r1 = mod_t._run(broker, output_dir=tmp_path)
    assert r1.ran, r1.reason
    assert [s for s in broker.sells if s[0] == MOD_SID] == [(MOD_SID, "CCC", 40.0)]
    assert mod_t._held(broker)[MOD_SID]["CCC"] == pytest.approx(30.0)

    # Next cycle, same session: the frozen selection still excludes CCC, and
    # the sell is recomputed from the held residual (held[s].held_qty).
    r2 = mod_t._run(broker, output_dir=tmp_path)
    assert r2.ran and r2.selection_reused
    assert [s for s in broker.sells if s[0] == MOD_SID] == [
        (MOD_SID, "CCC", 40.0), (MOD_SID, "CCC", pytest.approx(30.0))]
    assert "CCC" not in mod_t._held(broker)[MOD_SID]
    row = next(s for s in r2.sleeves if s["strategy_id"] == MOD_SID)
    (sell,) = [o for o in row["orders"] if o["side"] == "sell"]
    assert sell["close_reason"] == mod_t.ms.CLOSE_LEFT_TOP_K and sell["status"] == "filled"


# ===========================================================================
# 5. rule-arm sleeves (run_rule_arm_sleeves)
# ===========================================================================

RaBroker = _partial_first_sell(ra_t._FakeBroker)


@pytest.fixture
def ra_env(monkeypatch, tmp_path):
    """tests/test_rule_arm_sleeves.py's ``wall`` + ``paper_env``."""
    ra_t.pin_pre_rebase_s3(monkeypatch)
    wall = ra_t._Wall(ra_t.NOW)
    monkeypatch.setattr(ra_t.ras, "_wall_now", wall.now)
    monkeypatch.setattr(ra_t.ras, "_market_open_now", wall.is_open)
    for name, value in {
        "RULE_ARM_SLEEVES_ENABLED": True, "ADVISORY_ONLY": False, "PAPER_TRADING": True,
        "RULE_ARM_SLEEVE_CASH": ra_t.CASH, "RULE_ARM_MAX_ACCOUNT_FRACTION": 0.30,
        "FMP_PAPER_STARTING_CASH": 100000.0,
        "RULE_ARM_SLEEVE_WEIGHT_SCALE": ra_t.SCALE, "OUTPUT_DIR": tmp_path,
        "FORWARD_TEST_SKIP_REGIME_GATES": True, "MAX_ORDER_RATE_PER_MIN": 1000,
        "RISK_GATE_ENFORCE_MARKET_HOURS": True, "MAX_POSITION_WEIGHT": 1.0,
        "MACRO_REGIME_GATE_ENABLED": False,
        "ENTRY_DECISION_LOG_ENABLED": True, "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY": 0,
        "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR": 2, "PAPER_PIPELINE_MAX_RUNUP_20D": 0.0,
        "HMM_BEAR_MIN_SIZE_MULTIPLIER": 0.25, "PAPER_PIPELINE_SKIP_REGIME_GATES": True,
        "HMM_REGIME_GATE_MODE": "size_down", "PAPER_PIPELINE_ATR_STOP_MULTIPLE": 2.5,
        "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS": 5,
    }.items():
        monkeypatch.setattr(settings, name, value, raising=False)
    monkeypatch.setattr("execution.broker_selection.resolve_broker_backend", lambda: "fmp_paper")
    monkeypatch.setattr("execution.kill_switch.GlobalKillSwitch.is_active",
                        lambda self, *a, **k: False, raising=False)
    _freeze_paper_store(monkeypatch, ra_t.NOW)
    brokers_dir = tmp_path / "brokers"
    brokers_dir.mkdir()
    monkeypatch.setattr(ra_t, "_TMP_ROOT", str(brokers_dir))
    yield wall


def _ra_at(monkeypatch, wall, when: datetime) -> None:
    _freeze_paper_store(monkeypatch, when)
    wall.at = when


def test_rule_arm_signal_exit_resends_the_residual_next_cycle(ra_env, monkeypatch):
    wall = ra_env
    broker = RaBroker(ra_t.PRICES)
    ra_t._seed(broker)  # every run arm buys live's taken set at NOW
    held0 = {s: q["AAA"] for s, q in ra_t._held(broker).items() if "AAA" in q}
    assert ra_t.sid("A") in held0 and held0[ra_t.sid("A")] > 0

    rows = ra_t._hold_rows(AAA=ra_t._row("AAA", 50.0, signal="SELL"))
    _ra_at(monkeypatch, wall, ra_t.LATER)
    r1 = ra_t._run(broker, now=ra_t.LATER, rows=rows, payload=None)
    assert r1.ran, r1.reason
    first = {s: q for s, sym, q in broker.sells if sym == "AAA"}
    assert first == pytest.approx(held0)  # each arm sold its full holding
    residual = {s: q["AAA"] for s, q in ra_t._held(broker).items() if "AAA" in q}
    assert residual == pytest.approx({s: q - _capped(q) for s, q in held0.items()})

    # Next cycle, the row still says SELL: each arm sells exactly its residual.
    later = ra_t.LATER + timedelta(minutes=5)
    _ra_at(monkeypatch, wall, later)
    n = len(broker.sells)
    r2 = ra_t._run(broker, now=later, rows=rows, payload=None)
    assert r2.ran, r2.reason
    second = {s: q for s, sym, q in broker.sells[n:] if sym == "AAA"}
    assert len(broker.sells[n:]) == len(residual)
    assert second == pytest.approx(residual)
    assert not any("AAA" in q for q in ra_t._held(broker).values())
    assert ra_t._closed(broker, ra_t.sid("A"))["AAA"]["close_reason"] == "signal_sell"
