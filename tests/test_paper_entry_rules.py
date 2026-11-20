"""
tests/test_paper_entry_rules.py
===============================
Entry discipline and the protective ATR stop for the pipeline paper path
(execution/paper_entry_rules.py wired into
main_orchestrator._execute_broker_orders):

* PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY  -- daily BUY cap, fail closed
* PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR -- sector cap incl. UNKNOWN
* PAPER_PIPELINE_ATR_STOP_MULTIPLE        -- close below entry - m x ATR

Fully offline: the orchestrator tests reuse the MockBroker stack from
tests/test_execute_broker_orders.py, and the store tests use tmp_path SQLite.
Settings are patched on main_orchestrator.settings (the settings singleton).
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

import main_orchestrator
from execution import paper_entry_rules as rules
from execution.broker_base import OrderSide
from tests.test_execute_broker_orders import (
    MockBroker,
    _install_fmp_paper_stack,
    _make_ts_store,
    _tagged_pos,
)

PIPE = main_orchestrator.PIPELINE_STRATEGY_ID


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _flags(monkeypatch, *, entries=0, sector=0, atr=0.0, queue=False):
    s = main_orchestrator.settings
    monkeypatch.setattr(s, "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", entries, raising=False)
    monkeypatch.setattr(s, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", sector, raising=False)
    monkeypatch.setattr(s, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", atr, raising=False)
    monkeypatch.setattr(s, "PAPER_PIPELINE_PROBE_WEIGHT", 0.0, raising=False)
    monkeypatch.setattr(s, "EXECUTION_PRIORITY_QUEUE_ENABLED", queue, raising=False)
    # Pace the queue drain fast so the queue-path tests stay quick.
    monkeypatch.setattr(s, "EXECUTION_QUEUE_LEAK_RATE_PER_SEC", 1000.0, raising=False)


def _entries_today(monkeypatch, value):
    import data.paper_account_store as pas

    def _count(self, sid, start, end):
        if isinstance(value, Exception):
            raise value
        assert sid == PIPE
        return value

    monkeypatch.setattr(pas.PaperAccountStore, "count_filled_buys_between", _count)


def _entry_indicators(monkeypatch, mapping):
    import data.paper_account_store as pas

    def _read(self, sid):
        if isinstance(mapping, Exception):
            raise mapping
        return dict(mapping)

    monkeypatch.setattr(pas.PaperAccountStore, "open_position_entry_indicators", _read)


def _run(df, dry_run=False):
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=dry_run))


def _orders(broker):
    return [(o.symbol, o.side, round(o.qty, 6)) for o in broker.submitted]


def _stack(monkeypatch, positions=None, equity=100_000.0, gate=None):
    broker = MockBroker(positions=positions or [], equity=equity)
    tel = _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    if gate is not None:
        import execution.risk_gate as risk_mod
        monkeypatch.setattr(risk_mod, "PreTradeRiskGate", lambda *a, **k: gate)
    return broker, tel


def _info_text(tel):
    return " ".join(str(c.args[0]) % c.args[1:] for c in tel.info.call_args_list if c.args)


def _warning_args(tel):
    return [c.args for c in tel.warning.call_args_list if c.args]


class _RejectSymbolsGate:
    """Risk gate that fails the named symbols, on any side, and passes the rest."""

    def __init__(self, symbols):
        self.symbols = set(symbols)

    def run_all(self, intent, context, **_kw):
        if intent.symbol in self.symbols:
            return False, [SimpleNamespace(passed=False, check_name="test_gate", reason="rejected in test")]
        return True, []


def _row(symbol, signal, kelly, price, sector="Tech", atr=1.0, **extra):
    out = dict(extra)
    out.update([("Symbol", symbol), ("Action Signal", signal), ("Kelly Target", kelly),
                ("Price", price), ("sector", sector), ("ATR", atr)])
    return out


# A shuffled multi-row dashboard: buys, holds and exits interleaved.
_GOLDEN_ROWS = [
    _row("ZZZ", "BUY", 0.02, 10.0, "Tech"),
    _row("HELD1", "RISK REDUCE", 0.0, 50.0, "Energy", 2.0),
    _row("AAA", "STRONG BUY", 0.05, 20.0, "Tech"),
    _row("HOLDX", "HOLD", 0.04, 30.0, "Tech"),
    _row("MMM", "BUY", 0.05, 40.0, None),
    _row("HELD2", "HOLD", 0.0, 10.0, "Energy", 50.0),
    _row("BBB", "BUY", 0.01, 5.0, "Health"),
]


def _golden_positions():
    return [_tagged_pos("HELD1", 10.0, PIPE), _tagged_pos("HELD2", 7.0, PIPE)]


# ---------------------------------------------------------------------------
# flags at default -> identical orders to before this change
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("queue", [False, True])
def test_defaults_submit_exactly_the_old_order_list(monkeypatch, queue):
    _flags(monkeypatch, queue=queue)
    broker, _ = _stack(monkeypatch, positions=_golden_positions())
    _run(pd.DataFrame(_GOLDEN_ROWS))
    # Inline: dashboard row order. Queue: the URGENT sell first, then BUYs in row order.
    buys = [
        ("ZZZ", OrderSide.BUY, 200.0),
        ("AAA", OrderSide.BUY, 250.0),
        ("MMM", OrderSide.BUY, 125.0),
        ("BBB", OrderSide.BUY, 200.0),
    ]
    sell = ("HELD1", OrderSide.SELL, 10.0)
    expected = [sell] + buys if queue else [buys[0], sell] + buys[1:]
    assert _orders(broker) == expected


def test_defaults_never_read_the_ledger_for_entry_rules(monkeypatch):
    _flags(monkeypatch)
    _entries_today(monkeypatch, RuntimeError("must not be called"))
    _entry_indicators(monkeypatch, RuntimeError("must not be called"))
    broker, tel = _stack(monkeypatch, positions=_golden_positions())
    _run(pd.DataFrame(_GOLDEN_ROWS))
    assert len(broker.submitted) == 5
    assert not tel.warning.called
    assert "Entry discipline" not in _info_text(tel)


# ---------------------------------------------------------------------------
# daily entry cap
# ---------------------------------------------------------------------------

def test_entry_cap_orders_by_kelly_desc_then_symbol(monkeypatch):
    _flags(monkeypatch, entries=3)
    _entries_today(monkeypatch, 0)
    broker, _ = _stack(monkeypatch, positions=_golden_positions())
    _run(pd.DataFrame(_GOLDEN_ROWS))
    # Exits first, in original order. Then AAA and MMM (0.05, symbol asc), then
    # ZZZ (0.02). BBB (0.01) is over the cap. Score is never consulted.
    assert [o.symbol for o in broker.submitted] == ["HELD1", "AAA", "MMM", "ZZZ"]
    # Sizes are untouched: same quantities as the uncapped cycle.
    assert _orders(broker)[1:] == [
        ("AAA", OrderSide.BUY, 250.0), ("MMM", OrderSide.BUY, 125.0), ("ZZZ", OrderSide.BUY, 200.0),
    ]


def test_entry_cap_counts_buys_already_filled_today(monkeypatch):
    _flags(monkeypatch, entries=3)
    _entries_today(monkeypatch, 2)
    broker, tel = _stack(monkeypatch, positions=_golden_positions())
    _run(pd.DataFrame(_GOLDEN_ROWS))
    assert [o.symbol for o in broker.submitted] == ["HELD1", "AAA"]
    assert "daily_entry_cap=3" in _info_text(tel)


def test_entry_cap_boundary_already_at_cap_allows_no_buys(monkeypatch):
    _flags(monkeypatch, entries=3)
    _entries_today(monkeypatch, 3)
    broker, _ = _stack(monkeypatch, positions=_golden_positions())
    _run(pd.DataFrame(_GOLDEN_ROWS))
    assert _orders(broker) == [("HELD1", OrderSide.SELL, 10.0)]


def test_entry_cap_one_below_cap_allows_exactly_one(monkeypatch):
    _flags(monkeypatch, entries=3)
    _entries_today(monkeypatch, 2)
    broker, _ = _stack(monkeypatch)
    _run(pd.DataFrame(_GOLDEN_ROWS))
    assert [o.symbol for o in broker.submitted] == ["AAA"]


def test_entry_cap_over_cap_count_allows_no_buys(monkeypatch):
    _flags(monkeypatch, entries=2)
    _entries_today(monkeypatch, 15)
    broker, _ = _stack(monkeypatch)
    _run(pd.DataFrame(_GOLDEN_ROWS))
    assert broker.submitted == []


def test_entry_cap_ledger_failure_fails_closed_but_exits_still_run(monkeypatch):
    _flags(monkeypatch, entries=5)
    _entries_today(monkeypatch, RuntimeError("db locked"))
    broker, tel = _stack(monkeypatch, positions=_golden_positions())
    _run(pd.DataFrame(_GOLDEN_ROWS))
    assert _orders(broker) == [("HELD1", OrderSide.SELL, 10.0)]
    warned = " ".join(str(a[0]) for a in _warning_args(tel))
    assert "No new paper entries this cycle" in warned
    assert "entry_count_unavailable=4" in _info_text(tel)


@pytest.mark.parametrize("queue", [False, True])
def test_gate_rejected_buy_does_not_consume_the_budget(monkeypatch, queue):
    _flags(monkeypatch, entries=2, queue=queue)
    _entries_today(monkeypatch, 0)
    broker, _ = _stack(monkeypatch, gate=_RejectSymbolsGate(["AAA"]))
    _run(pd.DataFrame(_GOLDEN_ROWS))
    # AAA ranks first but the gate rejects it, so the two slots go to MMM and ZZZ.
    assert [o.symbol for o in broker.submitted] == ["MMM", "ZZZ"]


def test_queue_path_caps_at_drain_time(monkeypatch):
    _flags(monkeypatch, entries=1, queue=True)
    _entries_today(monkeypatch, 0)
    broker, tel = _stack(monkeypatch, positions=_golden_positions())
    _run(pd.DataFrame(_GOLDEN_ROWS))
    assert [o.symbol for o in broker.submitted] == ["HELD1", "AAA"]
    assert "daily_entry_cap=3" in _info_text(tel)


def test_entry_cap_is_deterministic_under_row_shuffles(monkeypatch):
    _flags(monkeypatch, entries=2)
    _entries_today(monkeypatch, 0)
    seen = set()
    for seed in range(5):
        broker, _ = _stack(monkeypatch)
        df = pd.DataFrame(_GOLDEN_ROWS).sample(frac=1.0, random_state=seed)
        _run(df)
        seen.add(tuple(o.symbol for o in broker.submitted))
    assert seen == set([("AAA", "MMM")])


def test_entry_cap_applies_to_probe_sized_buys_too(monkeypatch):
    _flags(monkeypatch, entries=1)
    _entries_today(monkeypatch, 0)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.01, raising=False)
    import data.paper_account_store as pas
    monkeypatch.setattr(pas.PaperAccountStore, "count_closed_trades", lambda self, sid: 0)
    extra = dict(Regime_Multiplier=1.0, GARCH_Vol=0.25, Meta_Label_Composite=1.0)
    rows = [_row("P2", "BUY", 0.0, 10.0, **extra), _row("P1", "BUY", 0.0, 10.0, **extra)]
    broker, _ = _stack(monkeypatch)
    _run(pd.DataFrame(rows))
    assert [o.symbol for o in broker.submitted] == ["P1"]


# ---------------------------------------------------------------------------
# sector cap
# ---------------------------------------------------------------------------

def test_sector_cap_counts_open_positions_and_same_cycle_buys(monkeypatch):
    _flags(monkeypatch, sector=2)
    rows = [
        _row("HELDT", "HOLD", 0.0, 10.0, "Tech"),
        _row("T1", "BUY", 0.03, 10.0, "Tech"),
        _row("T2", "BUY", 0.02, 10.0, "Tech"),
        _row("E1", "BUY", 0.01, 10.0, "Energy"),
    ]
    broker, tel = _stack(monkeypatch, positions=[_tagged_pos("HELDT", 5.0, PIPE)])
    _run(pd.DataFrame(rows))
    # HELDT (Tech) + T1 fill Tech, T2 is withheld, Energy still has room.
    assert [o.symbol for o in broker.submitted] == ["T1", "E1"]
    assert "sector_cap=1" in _info_text(tel)


def test_sector_cap_unknown_is_its_own_capped_bucket(monkeypatch):
    _flags(monkeypatch, sector=1)
    u3 = _row("U3", "BUY", 0.03, 10.0)
    del u3["sector"]
    rows = [
        _row("U1", "BUY", 0.05, 10.0, float("nan")),
        _row("U2", "BUY", 0.04, 10.0, "  "),
        u3,
        _row("K1", "BUY", 0.02, 10.0, "Tech"),
    ]
    broker, _ = _stack(monkeypatch)
    _run(pd.DataFrame(rows))
    assert [o.symbol for o in broker.submitted] == ["U1", "K1"]


def test_sector_cap_open_position_missing_from_dashboard_counts_as_unknown(monkeypatch):
    _flags(monkeypatch, sector=1)
    rows = [_row("U1", "BUY", 0.05, 10.0, None), _row("K1", "BUY", 0.02, 10.0, "Tech")]
    broker, _ = _stack(monkeypatch, positions=[_tagged_pos("GONE", 3.0, PIPE)])
    _run(pd.DataFrame(rows))
    assert [o.symbol for o in broker.submitted] == ["K1"]


def test_sector_cap_uses_capitalized_sector_column_as_fallback(monkeypatch):
    _flags(monkeypatch, sector=1)
    rows = [_row("A1", "BUY", 0.05, 10.0, None, Sector="Tech"),
            _row("A2", "BUY", 0.04, 10.0, None, Sector="Tech")]
    broker, _ = _stack(monkeypatch)
    _run(pd.DataFrame(rows))
    assert [o.symbol for o in broker.submitted] == ["A1"]


def test_sector_and_entry_caps_combine(monkeypatch):
    _flags(monkeypatch, entries=2, sector=1)
    _entries_today(monkeypatch, 0)
    broker, _ = _stack(monkeypatch)
    _run(pd.DataFrame(_GOLDEN_ROWS))
    # AAA (Tech) and MMM (UNKNOWN) use the 2 slots. ZZZ would also be Tech.
    assert [o.symbol for o in broker.submitted] == ["AAA", "MMM"]


def test_sector_cap_rejected_buy_does_not_count_toward_its_sector(monkeypatch):
    _flags(monkeypatch, sector=1, queue=True)
    rows = [_row("T1", "BUY", 0.05, 10.0, "Tech"), _row("T2", "BUY", 0.04, 10.0, "Tech")]
    broker, _ = _stack(monkeypatch, gate=_RejectSymbolsGate(["T1"]))
    _run(pd.DataFrame(rows))
    assert [o.symbol for o in broker.submitted] == ["T2"]


# ---------------------------------------------------------------------------
# ATR stop
# ---------------------------------------------------------------------------

def _stop_rows(price, atr=4.0, signal="HOLD", symbol="STP"):
    return pd.DataFrame([_row(symbol, signal, 0.0, price, "Tech", atr, Score=40.0)])


def _held(qty=12.0, strategy=PIPE):
    # _tagged_pos books avg_entry_price=100.0
    return [_tagged_pos("STP", qty, strategy)]


def _stop_ctx(intent):
    return json.loads(intent.decision_context["exit_context_json"])


@pytest.mark.parametrize("price,fires", [(90.0, True), (89.0, True), (90.01, False), (120.0, False)])
def test_atr_stop_trigger_boundary(monkeypatch, price, fires):
    # entry 100, ATR 4, m 2.5 -> stop 90.0
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict(STP=None))
    broker, _ = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(price))
    assert _orders(broker) == ([("STP", OrderSide.SELL, 12.0)] if fires else [])


def test_atr_stop_prefers_entry_snapshot_atr(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    # Entry ATR 2 -> stop 95, fires at 94. The dashboard ATR 10 (stop 75) would not.
    _entry_indicators(monkeypatch, dict(STP=dict(atr_at_entry=2.0)))
    broker, _ = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(94.0, atr=10.0))
    assert _orders(broker) == [("STP", OrderSide.SELL, 12.0)]
    ctx = _stop_ctx(broker.submitted[0])
    assert ctx["atr_source"] == "entry_snapshot"
    assert ctx["atr"] == 2.0
    assert ctx["stop_level"] == pytest.approx(95.0)


def test_atr_stop_entry_atr_can_also_keep_a_position_open(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    # Entry ATR 10 -> stop 75: no stop at 85 even though the dashboard ATR 4 (stop 90) would fire.
    _entry_indicators(monkeypatch, dict(STP=dict(atr_at_entry=10.0)))
    broker, _ = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(85.0, atr=4.0))
    assert broker.submitted == []


def test_atr_stop_falls_back_to_dashboard_atr_for_bad_entry_atr(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict(STP=dict(atr_at_entry=float("nan"))))
    broker, _ = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(89.0, atr=4.0))
    assert _stop_ctx(broker.submitted[0])["atr_source"] == "dashboard"


def test_atr_stop_snapshot_read_failure_uses_dashboard_atr(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, RuntimeError("db locked"))
    broker, tel = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(89.0, atr=4.0))
    assert _orders(broker) == [("STP", OrderSide.SELL, 12.0)]
    warned = " ".join(str(a[0]) for a in _warning_args(tel))
    assert "entry snapshots unavailable" in warned


@pytest.mark.parametrize("atr", [float("nan"), None, 0.0, -1.0])
def test_atr_stop_missing_atr_means_no_stop_and_a_warning(monkeypatch, atr):
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict())
    broker, tel = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(10.0, atr=atr))
    assert broker.submitted == []
    assert ("ATR stop not evaluated for %s: %s", "STP", "atr_unavailable") in _warning_args(tel)


def test_atr_stop_missing_atr_still_lets_risk_reduce_close(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict())
    broker, _ = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(10.0, atr=None, signal="RISK REDUCE"))
    assert _orders(broker) == [("STP", OrderSide.SELL, 12.0)]
    assert broker.submitted[0].decision_context["close_reason"] == "signal_risk_reduce"


def test_atr_stop_missing_price_means_no_stop(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict())
    broker, tel = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(float("nan")))
    assert broker.submitted == []
    assert ("ATR stop not evaluated for %s: %s", "STP", "price_unavailable") in _warning_args(tel)


def test_atr_stop_position_missing_from_dashboard_means_no_stop(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict(STP=dict(atr_at_entry=50.0)))
    broker, tel = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(10.0, symbol="OTHER"))
    assert broker.submitted == []
    assert ("ATR stop not evaluated for %s: %s", "STP", "not_in_dashboard") in _warning_args(tel)


def test_atr_stop_close_carries_stop_atr_reason_and_context(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict())
    broker, _ = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(85.0, atr=4.0))
    intent = broker.submitted[0]
    assert intent.priority.value == "urgent"
    assert intent.decision_context["close_reason"] == "stop_atr"
    ctx = _stop_ctx(intent)
    assert ctx["exit_trigger"] == "atr_stop"
    assert ctx["price_at_decision"] == 85.0
    assert ctx["entry_price"] == 100.0
    assert ctx["atr"] == 4.0
    assert ctx["atr_multiple"] == 2.5
    assert ctx["stop_level"] == pytest.approx(90.0)
    assert ctx["atr_source"] == "dashboard"
    assert ctx["held_qty"] == 12.0
    assert ctx["context_status"] == "ok"
    from execution.trade_context import apply_fill_kwargs
    assert apply_fill_kwargs(intent.decision_context)["close_reason"] == "stop_atr"


def test_risk_reduce_and_below_stop_closes_once_with_the_signal_reason(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict())
    broker, _ = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(50.0, signal="RISK REDUCE"))
    assert _orders(broker) == [("STP", OrderSide.SELL, 12.0)]
    assert broker.submitted[0].decision_context["close_reason"] == "signal_risk_reduce"


def test_atr_stop_never_touches_manual_positions(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict())
    broker, _ = _stack(monkeypatch, positions=_held(strategy="Manual Trade"))
    _run(_stop_rows(10.0))
    assert broker.submitted == []


def test_atr_stop_on_a_held_symbol_with_a_buy_signal(monkeypatch):
    # A held symbol showing BUY is not a new entry, so the stop still applies.
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict())
    broker, _ = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(80.0, signal="BUY"))
    assert _orders(broker) == [("STP", OrderSide.SELL, 12.0)]
    assert broker.submitted[0].decision_context["close_reason"] == "stop_atr"


def test_atr_stop_fires_once_for_duplicate_dashboard_rows(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict())
    broker, _ = _stack(monkeypatch, positions=_held())
    df = pd.concat([_stop_rows(80.0), _stop_rows(80.0)], ignore_index=True)
    _run(df)
    assert len(broker.submitted) == 1


def test_atr_stop_queue_path_sells_urgent_before_buys(monkeypatch):
    _flags(monkeypatch, atr=2.5, queue=True)
    _entry_indicators(monkeypatch, dict())
    rows = pd.DataFrame([_row("NEW", "BUY", 0.01, 10.0), _row("STP", "HOLD", 0.0, 80.0, "Tech", 4.0)])
    broker, _ = _stack(monkeypatch, positions=_held())
    _run(rows)
    assert [o.symbol for o in broker.submitted] == ["STP", "NEW"]


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("Technology", "Technology"), (" Energy ", "Energy"), (None, "UNKNOWN"), ("", "UNKNOWN"),
    ("n/a", "UNKNOWN"), ("Unknown", "UNKNOWN"), ("nan", "UNKNOWN"), (float("nan"), "UNKNOWN"),
])
def test_normalize_sector(raw, expected):
    assert rules.normalize_sector(raw) == expected


def test_order_rows_puts_non_candidates_first_and_sorts_by_kelly():
    recs = [
        _row("B", "BUY", float("nan"), 1.0),
        _row("X", "SELL", 0.0, 1.0),
        _row("C", "BUY", 0.1, 1.0),
        _row("A", "BUY", 0.1, 1.0),
        _row("H", "BUY", 0.9, 1.0),
    ]
    out = rules.order_rows_for_entry_caps(recs, set(["H"]))
    assert [r["Symbol"] for r in out] == ["X", "H", "A", "C", "B"]


def test_build_entry_budget_fails_closed_when_count_unknown():
    b = rules.build_entry_budget(max_new_entries_per_day=3, max_positions_per_sector=0,
                                 entries_today=None, open_symbols=[], sector_by_symbol=dict())
    assert b.check("Tech") == rules.SKIP_ENTRY_COUNT_UNAVAILABLE


def test_build_entry_budget_unknown_count_is_irrelevant_without_daily_cap():
    b = rules.build_entry_budget(max_new_entries_per_day=0, max_positions_per_sector=2,
                                 entries_today=None, open_symbols=["A"], sector_by_symbol=dict())
    assert b.remaining_entries is None
    assert b.sector_counts == dict(UNKNOWN=1)
    assert b.check("Tech") is None


def test_entry_budget_record_spends_both_caps():
    b = rules.build_entry_budget(max_new_entries_per_day=2, max_positions_per_sector=1,
                                 entries_today=0, open_symbols=[], sector_by_symbol=dict())
    assert b.check("Tech") is None
    b.record("Tech")
    assert b.check("Tech") == rules.SKIP_SECTOR_CAP
    assert b.check("Energy") is None
    b.record("Energy")
    assert b.check("Health") == rules.SKIP_DAILY_ENTRY_CAP


def test_et_day_bounds_cover_the_eastern_day_across_dst():
    # 2026-11-20 15:00 UTC = 10:00 EST -> [05:00 UTC, next 05:00 UTC)
    start, end = rules.et_day_bounds_utc(datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc))
    assert (start, end) == (datetime(2026, 11, 20, 5, 0), datetime(2026, 11, 21, 5, 0))
    # 2026-07-01 02:00 UTC is still June 30 in New York (EDT, UTC-4).
    start, end = rules.et_day_bounds_utc(datetime(2026, 7, 1, 2, 0, tzinfo=timezone.utc))
    assert (start, end) == (datetime(2026, 6, 30, 4, 0), datetime(2026, 7, 1, 4, 0))


def test_evaluate_atr_stop_never_guesses():
    d, why = rules.evaluate_atr_stop(symbol="X", entry_price=None, price=50, entry_atr=1,
                                     current_atr=1, multiple=2)
    assert (d, why) == (None, rules.STOP_SKIP_ENTRY_PRICE_UNAVAILABLE)
    d, why = rules.evaluate_atr_stop(symbol="X", entry_price=100, price=50, entry_atr=None,
                                     current_atr=float("inf"), multiple=2)
    assert (d, why) == (None, rules.STOP_SKIP_ATR_UNAVAILABLE)


def test_evaluate_atr_stops_off_when_multiple_is_zero():
    pos = [SimpleNamespace(symbol="X", qty=1.0, avg_entry_price=100.0)]
    rows = dict(X=_row("X", "HOLD", 0.0, 1.0, "Tech", 5.0))
    out = rules.evaluate_atr_stops(positions=pos, rows_by_symbol=rows, entry_indicators_by_symbol=dict(),
                                   multiple=0.0, signal_exit_symbols=[])
    assert out == (dict(), dict())


def test_evaluate_atr_stops_skips_signal_exits_and_shorts():
    pos = [SimpleNamespace(symbol="X", qty=1.0, avg_entry_price=100.0),
           SimpleNamespace(symbol="S", qty=-1.0, avg_entry_price=100.0)]
    rows = dict(X=_row("X", "RISK REDUCE", 0.0, 1.0, "Tech", 5.0), S=_row("S", "HOLD", 0.0, 1.0, "Tech", 5.0))
    out = rules.evaluate_atr_stops(positions=pos, rows_by_symbol=rows, entry_indicators_by_symbol=dict(),
                                   multiple=2.0, signal_exit_symbols=["X"])
    assert out == (dict(), dict())


# ---------------------------------------------------------------------------
# store read helpers + entry context
# ---------------------------------------------------------------------------

def _store(tmp_path):
    from data.paper_account_store import PaperAccountStore
    return PaperAccountStore(db_url="sqlite:///" + str(tmp_path / "store.db"))


def test_count_filled_buys_between_counts_only_filled_pipeline_buys(tmp_path):
    from data.paper_account_store import PaperOrder
    from db_config import session_scope

    store = _store(tmp_path)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with session_scope(store.Session) as s:
        for coid, side, status, sid, ts in [
            ("a", "buy", "filled", PIPE, now),
            ("b", "buy", "partially_filled", PIPE, now),
            ("c", "buy", "rejected", PIPE, now),
            ("d", "sell", "filled", PIPE, now),
            ("e", "buy", "filled", "Manual Trade", now),
            ("f", "buy", "filled", PIPE, now - timedelta(days=2)),
        ]:
            s.add(PaperOrder(client_order_id=coid, symbol="X", side=side, qty=1.0, filled_qty=1.0,
                             status=status, strategy_id=sid, timestamp=ts))
    got = store.count_filled_buys_between(PIPE, now - timedelta(hours=1), now + timedelta(hours=1))
    assert got == 2


def test_open_position_entry_indicators_reads_snapshot_json(tmp_path):
    store = _store(tmp_path)
    ok = store.apply_fill(
        client_order_id="o1", symbol="KRO", side="buy", qty=10.0, fill_price=7.5,
        strategy_id=PIPE, provenance="signal_driven",
        key_indicators_json=json.dumps(dict(atr_at_entry=0.42, score=63.0)),
    )
    assert ok
    store.apply_fill(client_order_id="o2", symbol="MAN", side="buy", qty=1.0, fill_price=5.0,
                     strategy_id="Manual Trade")
    store.apply_fill(client_order_id="o3", symbol="NOSNAP", side="buy", qty=1.0, fill_price=5.0,
                     strategy_id=PIPE)
    out = store.open_position_entry_indicators(PIPE)
    assert set(out) == set(["KRO", "NOSNAP"])
    assert rules.entry_atr_from_indicators(out["KRO"]) == pytest.approx(0.42)
    assert rules.entry_atr_from_indicators(out["NOSNAP"]) is None


def test_entry_context_records_atr_at_entry():
    from execution.trade_context import build_entry_context
    ctx = build_entry_context(dict(ATR=1.25), sizing_source="kelly",
                              effective_weight=0.01, equity=1000.0, price=10.0)
    assert json.loads(ctx["key_indicators_json"])["atr_at_entry"] == 1.25
    ctx = build_entry_context(dict(ATR=0.0), sizing_source="kelly",
                              effective_weight=0.01, equity=1000.0, price=10.0)
    assert json.loads(ctx["key_indicators_json"])["atr_at_entry"] is None


def test_stop_exit_context_is_honest_about_gaps():
    from execution.trade_context import build_stop_exit_context
    ctx = build_stop_exit_context(dict(), held_qty=1.0, entry_price=100.0, atr=float("nan"),
                                  atr_source="dashboard", multiple=2.5, stop_level=None,
                                  price_at_decision=80.0)
    assert ctx["close_reason"] == "stop_atr"
    payload = json.loads(ctx["exit_context_json"])
    assert payload["atr"] is None
    assert payload["context_status"] == "partial"
    assert not any(isinstance(v, float) and math.isnan(v) for v in payload.values())


def test_stop_close_reason_fits_the_store_pattern():
    from data.paper_account_store import PaperAccountStore
    from execution.trade_context import STOP_ATR_CLOSE_REASON
    assert PaperAccountStore._normalize_close_reason(STOP_ATR_CLOSE_REASON) == "stop_atr"


def test_new_settings_default_to_today_and_need_typed_confirmation():
    from settings import Settings
    from settings_keysets import DANGEROUS_KEYS
    from shared.env_io import ALLOWED_KEYS
    fields = Settings.model_fields
    assert fields["PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY"].default == 0
    assert fields["PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR"].default == 0
    assert fields["PAPER_PIPELINE_ATR_STOP_MULTIPLE"].default == 0.0
    for key in ("PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
                "PAPER_PIPELINE_ATR_STOP_MULTIPLE"):
        assert key in DANGEROUS_KEYS
        assert key in ALLOWED_KEYS
