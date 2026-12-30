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

def _flags(monkeypatch, *, entries=0, sector=0, atr=0.0, queue=False, cooldown=0):
    s = main_orchestrator.settings
    monkeypatch.setattr(s, "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS", cooldown, raising=False)
    monkeypatch.setattr(s, "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", entries, raising=False)
    monkeypatch.setattr(s, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", sector, raising=False)
    monkeypatch.setattr(s, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", atr, raising=False)
    monkeypatch.setattr(s, "PAPER_PIPELINE_PROBE_WEIGHT", 0.0, raising=False)
    monkeypatch.setattr(s, "EXECUTION_PRIORITY_QUEUE_ENABLED", queue, raising=False)
    # Disable queue pacing so the queue-path tests stay quick (a positive rate
    # is now paced under MAX_ORDER_RATE_PER_MIN: execution/priority_queue.py::
    # effective_leak_rate; tests/test_priority_queue_rate_pacing.py covers it).
    monkeypatch.setattr(s, "EXECUTION_QUEUE_LEAK_RATE_PER_SEC", -1, raising=False)


def _no_observed_blackout(monkeypatch):
    """No rule-study arm observes the earnings blackout (S3 arm H does, in the
    registry): pins these tests to live's own rules, so "the earnings store is
    never read while the blackout is off" still means what it says.
    tests/test_s3_arm_h_earnings_blackout.py covers the observed path."""
    import execution.rule_studies as rs

    monkeypatch.setattr(rs, "earnings_observation_days", lambda studies=None: 0)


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


def _stop_history(monkeypatch, symbols, calls=None):
    import data.paper_account_store as pas

    def _read(self, sid, reason, since):
        if calls is not None:
            calls.append((sid, reason, since))
        if isinstance(symbols, Exception):
            raise symbols
        return set(symbols)

    monkeypatch.setattr(pas.PaperAccountStore, "symbols_closed_with_reason_since", _read)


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
    _row("MMM", "BUY", 0.045, 40.0, None),
    _row("HELD2", "HOLD", 0.0, 10.0, "Energy", 50.0),
    _row("BBB", "BUY", 0.01, 5.0, "Health"),
]


def _golden_positions():
    return [_tagged_pos("HELD1", 10.0, PIPE), _tagged_pos("HELD2", 7.0, PIPE)]


# ---------------------------------------------------------------------------
# flags at default -> identical orders to before this change
# ---------------------------------------------------------------------------

def _probe_on(monkeypatch, weight=0.01):
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", weight, raising=False)
    import data.paper_account_store as pas
    monkeypatch.setattr(pas.PaperAccountStore, "count_closed_trades", lambda self, sid: 0)


_PROBE_EXTRA = dict(Regime_Multiplier=1.0, GARCH_Vol=0.25, Meta_Label_Composite=1.0,
                    DualMomentum_Signal="disabled")


@pytest.mark.parametrize("queue", [False, True])
def test_defaults_submit_exactly_the_old_order_list(monkeypatch, queue):
    _flags(monkeypatch, queue=queue)
    _probe_on(monkeypatch)
    rows = list(_GOLDEN_ROWS)
    # A zero-Kelly BUY sized by the cold-start probe (1% of $100k at $10).
    rows.insert(3, _row("PRB", "BUY", 0.0, 10.0, "Tech", 1.0, **_PROBE_EXTRA))
    broker, _ = _stack(monkeypatch, positions=_golden_positions())
    _run(pd.DataFrame(rows))
    # Inline: dashboard row order. Queue: the URGENT sell first, then BUYs in row order.
    buys = [
        ("ZZZ", OrderSide.BUY, 200.0),
        ("AAA", OrderSide.BUY, 250.0),
        ("PRB", OrderSide.BUY, 100.0),
        ("MMM", OrderSide.BUY, 112.5),
        ("BBB", OrderSide.BUY, 200.0),
    ]
    sell = ("HELD1", OrderSide.SELL, 10.0)
    expected = [sell] + buys if queue else [buys[0], sell] + buys[1:]
    assert _orders(broker) == expected


def test_defaults_never_read_the_ledger_for_entry_rules(monkeypatch):
    _flags(monkeypatch)
    _no_observed_blackout(monkeypatch)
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

def test_entry_cap_orders_by_kelly_desc(monkeypatch):
    _flags(monkeypatch, entries=3)
    _entries_today(monkeypatch, 0)
    broker, _ = _stack(monkeypatch, positions=_golden_positions())
    _run(pd.DataFrame(_GOLDEN_ROWS))
    # Exits first, in original order. Then AAA (0.05), MMM (0.045), ZZZ (0.02).
    # BBB (0.01) is over the cap. Score is never consulted.
    assert [o.symbol for o in broker.submitted] == ["HELD1", "AAA", "MMM", "ZZZ"]
    # Sizes are untouched: same quantities as the uncapped cycle.
    assert _orders(broker)[1:] == [
        ("AAA", OrderSide.BUY, 250.0), ("MMM", OrderSide.BUY, 112.5), ("ZZZ", OrderSide.BUY, 200.0),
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


def _neutral_first(symbols):
    """Which of equal-Kelly symbols the neutral tie-break puts first today."""
    now = datetime.now(timezone.utc)
    return min(symbols, key=lambda s: (rules.neutral_tiebreak(s, now), s))


def test_entry_cap_applies_to_probe_sized_buys_too(monkeypatch):
    _flags(monkeypatch, entries=1)
    _entries_today(monkeypatch, 0)
    _probe_on(monkeypatch)
    syms = ["P2", "P1", "P3"]
    rows = [_row(s, "BUY", 0.0, 10.0, **_PROBE_EXTRA) for s in syms]
    broker, _ = _stack(monkeypatch)
    _run(pd.DataFrame(rows))
    assert [o.symbol for o in broker.submitted] == [_neutral_first(syms)]


def test_duplicate_buy_rows_spend_at_most_one_slot(monkeypatch):
    _flags(monkeypatch, entries=2)
    _entries_today(monkeypatch, 0)
    rows = [_row("DUP", "BUY", 0.05, 10.0), _row("DUP", "BUY", 0.05, 10.0), _row("TWO", "BUY", 0.01, 10.0)]
    broker, _ = _stack(monkeypatch)
    _run(pd.DataFrame(rows))
    assert [o.symbol for o in broker.submitted] == ["DUP", "TWO"]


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
    _run(_stop_rows(85.0, atr=atr))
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
    now = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
    out = rules.order_rows_for_entry_caps(recs, set(["H"]), now=now)
    tie = sorted(["A", "C"], key=lambda s: rules.neutral_tiebreak(s, now))
    assert [r["Symbol"] for r in out] == ["X", "H"] + tie + ["B"]


def test_neutral_tiebreak_is_not_alphabetical_and_reshuffles_daily():
    syms = ["S%02d" % i for i in range(40)]
    rows = [_row(s, "BUY", 0.0, 1.0) for s in syms]
    orders = []
    for day in (18, 19, 20):
        now = datetime(2026, 11, day, 15, 0, tzinfo=timezone.utc)
        out = [r["Symbol"] for r in rules.order_rows_for_entry_caps(rows, set(), now=now)]
        again = [r["Symbol"] for r in rules.order_rows_for_entry_caps(list(reversed(rows)), set(), now=now)]
        assert out == again  # deterministic within a day, independent of row order
        orders.append(out)
    assert all(o != sorted(syms) for o in orders)
    assert len(set(tuple(o) for o in orders)) == 3


def test_order_rows_keeps_the_best_ranked_duplicate():
    recs = [_row("D", "BUY", 0.01, 1.0, "Low"), _row("D", "BUY", 0.09, 1.0, "High")]
    out = rules.order_rows_for_entry_caps(recs, set(), now=datetime(2026, 11, 20, tzinfo=timezone.utc))
    assert [(r["Symbol"], r["sector"]) for r in out] == [("D", "High")]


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


def test_new_settings_default_on_and_need_typed_confirmation():
    from settings import Settings
    from settings_keysets import DANGEROUS_KEYS
    from shared.env_io import ALLOWED_KEYS
    fields = Settings.model_fields
    # Entry caps ship off since 2026-11-25 (operator: no caps; S3 amendment 8).
    assert fields["PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY"].default == 0
    assert fields["PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR"].default == 0
    assert fields["PAPER_PIPELINE_ATR_STOP_MULTIPLE"].default == 2.5
    for key in ("PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
                "PAPER_PIPELINE_ATR_STOP_MULTIPLE"):
        assert key in DANGEROUS_KEYS
        assert key in ALLOWED_KEYS


# ---------------------------------------------------------------------------
# review fixes (2026-11-20): rule failures never cancel exits
# ---------------------------------------------------------------------------

def _boom(*_a, **_k):
    raise RuntimeError("rule exploded")


def _exit_and_buy_rows():
    return pd.DataFrame([
        _row("NEW", "BUY", 0.05, 10.0),
        _row("STP", "RISK REDUCE", 0.0, 95.0, "Tech", 4.0),
    ])


@pytest.mark.parametrize("helper", ["build_entry_budget", "order_rows_for_entry_caps", "row_sector"])
@pytest.mark.parametrize("queue", [False, True])
def test_broken_entry_rule_withholds_buys_but_exits_still_sell(monkeypatch, helper, queue):
    _flags(monkeypatch, entries=3, sector=2, queue=queue)
    _entries_today(monkeypatch, 0)
    monkeypatch.setattr(rules, helper, _boom)
    broker, tel = _stack(monkeypatch, positions=_held())
    _run(_exit_and_buy_rows())
    assert _orders(broker) == [("STP", OrderSide.SELL, 12.0)]
    assert broker.submitted[0].decision_context["close_reason"] == "signal_risk_reduce"
    assert "entry_rules_error=1" in _info_text(tel)
    assert tel.warning.called


@pytest.mark.parametrize("queue", [False, True])
def test_broken_stop_evaluation_means_no_stops_but_exits_still_sell(monkeypatch, queue):
    _flags(monkeypatch, atr=2.5, queue=queue)
    _entry_indicators(monkeypatch, dict())
    _stop_history(monkeypatch, set())
    monkeypatch.setattr(rules, "evaluate_atr_stops", _boom)
    other = _tagged_pos("LOW", 5.0, PIPE)  # far below any stop, but stops are off this cycle
    broker, tel = _stack(monkeypatch, positions=_held() + [other])
    df = pd.concat([_exit_and_buy_rows(), pd.DataFrame([_row("LOW", "HOLD", 0.0, 60.0, "Tech", 4.0)])],
                   ignore_index=True)
    _run(df)
    assert sorted(o.symbol for o in broker.submitted) == ["NEW", "STP"]
    warned = " ".join(str(a[0]) for a in _warning_args(tel))
    assert "No stops this cycle" in warned


def test_entry_rules_import_failure_fails_closed_for_buys_only(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def _imp(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "execution" and fromlist and "paper_entry_rules" in fromlist:
            raise ImportError("simulated")
        return real_import(name, globals, locals, fromlist, level)

    _flags(monkeypatch, entries=3)
    monkeypatch.setattr(builtins, "__import__", _imp)
    broker, tel = _stack(monkeypatch, positions=_held())
    _run(_exit_and_buy_rows())
    assert _orders(broker) == [("STP", OrderSide.SELL, 12.0)]
    assert "entry_rules_error=1" in _info_text(tel)


# ---------------------------------------------------------------------------
# review fixes: store reads fail closed on a DB error
# ---------------------------------------------------------------------------

def _broken_inspect(_engine):
    raise RuntimeError("database is locked")


@pytest.mark.parametrize("call", [
    lambda st: st.count_filled_buys_between(PIPE, datetime(2026, 1, 1), datetime(2026, 1, 2)),
    lambda st: st.open_position_entry_indicators(PIPE),
    lambda st: st.symbols_closed_with_reason_since(PIPE, "stop_atr", datetime(2026, 1, 1)),
])
def test_readonly_store_helpers_raise_on_db_error_instead_of_reporting_empty(tmp_path, monkeypatch, call):
    import data.paper_account_store as pas
    _store(tmp_path)  # create the schema
    ro = pas.PaperAccountStore(db_url="sqlite:///" + str(tmp_path / "store.db"), readonly=True)
    monkeypatch.setattr(pas, "inspect", _broken_inspect)
    with pytest.raises(RuntimeError):
        call(ro)


def test_readonly_store_helpers_report_empty_only_when_table_is_missing(tmp_path):
    import sqlite3
    from data.paper_account_store import PaperAccountStore
    db = tmp_path / "empty.db"
    sqlite3.connect(str(db)).close()
    ro = PaperAccountStore(db_url="sqlite:///" + str(db), readonly=True)
    assert ro.count_filled_buys_between(PIPE, datetime(2026, 1, 1), datetime(2026, 1, 2)) == 0
    assert ro.open_position_entry_indicators(PIPE) == dict()
    assert ro.symbols_closed_with_reason_since(PIPE, "stop_atr", datetime(2026, 1, 1)) == set()


def test_daily_count_db_error_through_the_real_store_blocks_buys(monkeypatch):
    import data.paper_account_store as pas
    _flags(monkeypatch, entries=3)
    monkeypatch.setattr(pas, "inspect", _broken_inspect)
    broker, tel = _stack(monkeypatch, positions=_held())
    _run(_exit_and_buy_rows())
    assert _orders(broker) == [("STP", OrderSide.SELL, 12.0)]
    assert "entry_count_unavailable=1" in _info_text(tel)


# ---------------------------------------------------------------------------
# review fixes: re-entry cooldown after an ATR stop
# ---------------------------------------------------------------------------

def _cooldown_rows():
    return pd.DataFrame([_row("WAS", "BUY", 0.05, 10.0), _row("OK", "BUY", 0.04, 10.0)])


@pytest.mark.parametrize("queue", [False, True])
def test_cooldown_withholds_a_recently_stopped_symbol(monkeypatch, queue):
    calls = []
    _flags(monkeypatch, atr=2.5, cooldown=5, queue=queue)
    _stop_history(monkeypatch, set(["WAS"]), calls)
    broker, tel = _stack(monkeypatch)
    _run(_cooldown_rows())
    assert [o.symbol for o in broker.submitted] == ["OK"]
    assert "stop_reentry_cooldown=1" in _info_text(tel)
    sid, reason, since = calls[0]
    assert (sid, reason) == (PIPE, "stop_atr")
    assert since == rules.cooldown_since_utc(datetime.now(timezone.utc), 5)


def test_cooldown_read_failure_withholds_all_buys_but_exits_run(monkeypatch):
    _flags(monkeypatch, atr=2.5, cooldown=5)
    _stop_history(monkeypatch, RuntimeError("db locked"))
    _entry_indicators(monkeypatch, dict())
    broker, tel = _stack(monkeypatch, positions=_held())
    _run(_exit_and_buy_rows())
    assert _orders(broker) == [("STP", OrderSide.SELL, 12.0)]
    assert "stop_cooldown_unavailable=1" in _info_text(tel)


def test_cooldown_not_consulted_while_the_stop_is_off(monkeypatch):
    _flags(monkeypatch, atr=0.0, cooldown=5)
    _stop_history(monkeypatch, RuntimeError("must not be called"))
    broker, _ = _stack(monkeypatch)
    _run(_cooldown_rows())
    assert [o.symbol for o in broker.submitted] == ["WAS", "OK"]


def test_cooldown_zero_disables_it(monkeypatch):
    _flags(monkeypatch, atr=2.5, cooldown=0)
    _stop_history(monkeypatch, RuntimeError("must not be called"))
    broker, _ = _stack(monkeypatch)
    _run(_cooldown_rows())
    assert [o.symbol for o in broker.submitted] == ["WAS", "OK"]


def test_cooldown_since_covers_stop_day_plus_n():
    now = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)  # Fri 10:00 ET
    # 5 days -> stops from ET Sun 2026-11-15 00:00 (= 05:00 UTC) onwards still block.
    assert rules.cooldown_since_utc(now, 5) == datetime(2026, 11, 15, 5, 0)


def test_symbols_closed_with_reason_since_reads_only_matching_stops(tmp_path):
    from data.paper_account_store import PaperClosedTrade
    from db_config import session_scope
    store = _store(tmp_path)
    now = datetime(2026, 11, 20, 15, 0)
    with session_scope(store.Session) as s:
        for sym, reason, sid, ts in [
            ("A", "stop_atr", PIPE, now),
            ("B", "signal_risk_reduce", PIPE, now),
            ("C", "stop_atr", "Manual Trade", now),
            ("D", "stop_atr", PIPE, now - timedelta(days=30)),
        ]:
            s.add(PaperClosedTrade(strategy_id=sid, symbol=sym, side="sell", qty=1.0, entry_price=10.0,
                                   exit_ts=ts, exit_price=9.0, realized_pnl=-1.0, close_reason=reason))
    got = store.symbols_closed_with_reason_since(PIPE, "stop_atr", now - timedelta(days=5))
    assert got == set(["A"])


def test_cooldown_default_is_off_and_is_registered():
    from settings import Settings
    from settings_keysets import DANGEROUS_KEYS
    from shared.env_io import ALLOWED_KEYS
    key = "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS"
    assert Settings.model_fields[key].default == 0  # off since 2026-11-25 (S3 amendment 8)
    assert key in DANGEROUS_KEYS
    assert key in ALLOWED_KEYS


# ---------------------------------------------------------------------------
# review fixes: implausible price ratio guard
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("price", [49.0, 201.0])
def test_atr_stop_skips_implausible_price_ratio(monkeypatch, price):
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict())
    broker, tel = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(price, atr=4.0))
    assert broker.submitted == []
    assert ("ATR stop not evaluated for %s: %s", "STP", "implausible_price_ratio") in _warning_args(tel)


def test_atr_stop_implausible_price_still_lets_risk_reduce_close(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict())
    broker, _ = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(30.0, signal="RISK REDUCE"))
    assert broker.submitted[0].decision_context["close_reason"] == "signal_risk_reduce"


def test_atr_stop_fires_at_the_low_edge_of_the_plausible_band(monkeypatch):
    _flags(monkeypatch, atr=2.5)
    _entry_indicators(monkeypatch, dict())
    broker, _ = _stack(monkeypatch, positions=_held())
    _run(_stop_rows(50.0, atr=4.0))  # ratio exactly 0.5 is plausible
    assert broker.submitted[0].decision_context["close_reason"] == "stop_atr"


# ===========================================================================
# Earnings blackout (PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS) and run-up filter
# (PAPER_PIPELINE_MAX_RUNUP_20D) -- Options 5 and 3 of
# docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md
# ===========================================================================

from datetime import date as date_  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from execution import agentic_preflight  # noqa: E402

_ET = ZoneInfo("America/New_York")


def _filters(monkeypatch, *, blackout=0, runup=0.0, fmp=True):
    """Set the two new settings. ``raising=True`` (the default): this fails on
    a tree where the fields don't exist."""
    s = main_orchestrator.settings
    monkeypatch.setattr(s, "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", blackout)
    monkeypatch.setattr(s, "PAPER_PIPELINE_MAX_RUNUP_20D", runup)
    monkeypatch.setattr(s, "FMP_EARNINGS_ENABLED", fmp)


def _earnings(monkeypatch, mapping, calls=None):
    """Stub ``HistoricalStore.next_earnings_by_symbol`` (and a no-op ctor).

    ``mapping`` is ``{SYM: info}`` (only requested symbols come back, like the
    real reader) or an Exception to raise.
    """
    import data.historical_store as hs

    def _read(self, symbols, on_or_after, **_kwargs):
        syms = sorted(symbols)
        if calls is not None:
            calls.append((syms, on_or_after))
        if isinstance(mapping, Exception):
            raise mapping
        return {k: v for k, v in mapping.items() if k in set(syms)}

    monkeypatch.setattr(hs.HistoricalStore, "__init__", lambda self, *a, **k: None)
    monkeypatch.setattr(hs.HistoricalStore, "next_earnings_by_symbol", _read)


def _today_et():
    return datetime.now(timezone.utc).astimezone(_ET).date()


def _fresh(next_date, hours_ago=1.0):
    fetched = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    nd = None if next_date is None else (
        next_date if isinstance(next_date, str) else next_date.isoformat()
    )
    return {"next_date": nd, "fetched_at": fetched.isoformat()}


def _in_days(n):
    return _today_et() + timedelta(days=n)


# ---------------------------------------------------------------------------
# 1. both at 0 -> exactly today's orders, and the earnings store is never read
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("queue", [False, True])
def test_new_filters_off_submit_exactly_the_old_order_list(monkeypatch, queue):
    _flags(monkeypatch, queue=queue)
    _filters(monkeypatch, blackout=0, runup=0.0)
    _probe_on(monkeypatch)
    _no_observed_blackout(monkeypatch)
    import data.historical_store as hs

    def _must_not_read(*_a, **_k):
        raise AssertionError("the earnings store must not be read while the blackout is off")

    monkeypatch.setattr(hs.HistoricalStore, "__init__", _must_not_read)
    monkeypatch.setattr(hs.HistoricalStore, "next_earnings_by_symbol", _must_not_read)
    # Run-ups that the filter WOULD withhold (huge, NaN, string) if it were on.
    rows = [dict(r, ROC_20=v) for r, v in zip(_GOLDEN_ROWS, [5.0, 1.0, float("nan"), "x", 9.9, 0.0, 3.0])]
    rows.insert(3, _row("PRB", "BUY", 0.0, 10.0, "Tech", 1.0, ROC_20=7.0, **_PROBE_EXTRA))
    broker, tel = _stack(monkeypatch, positions=_golden_positions())
    _run(pd.DataFrame(rows))
    buys = [
        ("ZZZ", OrderSide.BUY, 200.0),
        ("AAA", OrderSide.BUY, 250.0),
        ("PRB", OrderSide.BUY, 100.0),
        ("MMM", OrderSide.BUY, 112.5),
        ("BBB", OrderSide.BUY, 200.0),
    ]
    sell = ("HELD1", OrderSide.SELL, 10.0)
    expected = [sell] + buys if queue else [buys[0], sell] + buys[1:]
    assert _orders(broker) == expected
    assert "Earnings blackout" not in _info_text(tel)
    assert "Entry discipline" not in _info_text(tel)
    assert not tel.warning.called


# ---------------------------------------------------------------------------
# 2. defaults, bounds and registration
# ---------------------------------------------------------------------------

def test_filter_settings_default_on_bounded_and_need_typed_confirmation():
    from pydantic import ValidationError

    from settings import Settings
    from settings_keysets import DANGEROUS_KEYS, SAFETY_CRITICAL_KEY_REASONS
    from shared.env_io import ALLOWED_KEYS
    fields = Settings.model_fields
    assert fields["PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS"].default == 0  # off since 2026-11-25 (S3 amendment 8)
    assert fields["PAPER_PIPELINE_MAX_RUNUP_20D"].default == 0.0  # off since 2026-11-25 (S3 amendment 8)
    for key in ("PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", "PAPER_PIPELINE_MAX_RUNUP_20D"):
        assert key in DANGEROUS_KEYS
        assert SAFETY_CRITICAL_KEY_REASONS[key]
        assert key in ALLOWED_KEYS
    for bad in ({"PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS": 31},
                {"PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS": -1},
                {"PAPER_PIPELINE_MAX_RUNUP_20D": -0.01},
                {"PAPER_PIPELINE_MAX_RUNUP_20D": 2.01},
                {"PAPER_PIPELINE_MAX_RUNUP_20D": float("inf")},
                {"PAPER_PIPELINE_MAX_RUNUP_20D": float("nan")}):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **bad)


def test_reason_strings_are_the_agentic_preflights():
    assert rules.SKIP_EARNINGS_WITHIN_BLACKOUT == agentic_preflight.EARNINGS_WITHIN_BLACKOUT
    assert rules.SKIP_EARNINGS_DATE_UNAVAILABLE == agentic_preflight.EARNINGS_DATE_UNAVAILABLE
    assert rules.SKIP_EARNINGS_WITHIN_BLACKOUT == "earnings_within_blackout"
    assert rules.SKIP_EARNINGS_DATE_UNAVAILABLE == "earnings_date_unavailable"
    assert rules.SKIP_RUNUP_ABOVE_MAX == "runup_20d_above_max"
    assert rules.SKIP_RUNUP_UNAVAILABLE == "runup_20d_unavailable"
    assert rules.EARNINGS_NONE_LISTED == "earnings_none_listed"
    assert rules.EARNINGS_MAX_FETCH_AGE_HOURS == 72


# ---------------------------------------------------------------------------
# 3. earnings window boundaries (calendar days, US/Eastern)
# ---------------------------------------------------------------------------

_N = 3


@pytest.mark.parametrize("offset,withheld", [(-1, False), (0, True), (_N, True), (_N + 1, False)])
def test_earnings_window_boundaries_helper(offset, withheld):
    today = date_(2026, 11, 20)
    now = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
    info = {"next_date": (today + timedelta(days=offset)).isoformat(),
            "fetched_at": (now - timedelta(hours=2)).isoformat()}
    why = rules.earnings_blackout_reason(info, today, _N, now)
    assert why == (rules.SKIP_EARNINGS_WITHIN_BLACKOUT if withheld else None)


@pytest.mark.parametrize("offset,withheld", [(-1, False), (0, True), (_N, True), (_N + 1, False)])
@pytest.mark.parametrize("queue", [False, True])
def test_earnings_window_boundaries_in_the_orchestrator(monkeypatch, offset, withheld, queue):
    _flags(monkeypatch, queue=queue)
    _filters(monkeypatch, blackout=_N)
    calls = []
    _earnings(monkeypatch, {"ERN": _fresh(_in_days(offset)), "OK": _fresh(_in_days(30))}, calls)
    broker, tel = _stack(monkeypatch)
    _run(pd.DataFrame([_row("ERN", "BUY", 0.05, 10.0), _row("OK", "BUY", 0.04, 10.0)]))
    bought = [o.symbol for o in broker.submitted]
    assert bought == (["OK"] if withheld else ["ERN", "OK"])
    assert calls == [(["ERN", "OK"], _today_et().isoformat())]
    if withheld:
        assert "earnings_within_blackout=1" in _info_text(tel)


def test_earnings_window_counts_from_the_eastern_date_not_utc():
    # 02:00 UTC on Nov 21 is still Nov 20 in New York.
    now = datetime(2026, 11, 21, 2, 0, tzinfo=timezone.utc)
    today_et = now.astimezone(_ET).date()
    assert today_et == date_(2026, 11, 20)
    info = {"next_date": "2026-11-23", "fetched_at": now.isoformat()}
    assert rules.earnings_blackout_reason(info, today_et, 3, now) == rules.SKIP_EARNINGS_WITHIN_BLACKOUT
    assert rules.earnings_blackout_reason(info, today_et, 2, now) is None


def test_earnings_blackout_helper_off_when_days_is_zero():
    now = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
    assert rules.earnings_blackout_reason(None, now.date(), 0, now) is None


# ---------------------------------------------------------------------------
# 4. missing / stale data fails closed; a store failure blocks BUYs, not exits
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("info", [
    None,                                                   # never checked
    {"next_date": None, "fetched_at": None},
    {"next_date": "2027-01-01", "fetched_at": "not-a-time"},
    {"next_date": "garbage", "fetched_at": "2026-11-20T14:00:00+00:00"},
])
def test_earnings_unknown_is_unavailable(info):
    now = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
    why = rules.earnings_blackout_reason(info, date_(2026, 11, 20), 3, now)
    assert why == rules.SKIP_EARNINGS_DATE_UNAVAILABLE


def test_earnings_staleness_boundary_is_72_hours():
    now = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
    today = date_(2026, 11, 20)

    def _info(age):
        return {"next_date": None, "fetched_at": (now - age).isoformat()}

    assert rules.earnings_blackout_reason(_info(timedelta(hours=72)), today, 3, now) is None
    assert rules.earnings_blackout_reason(
        _info(timedelta(hours=72, seconds=1)), today, 3, now) == rules.SKIP_EARNINGS_DATE_UNAVAILABLE
    # A fetched_at in the future is corrupt, not "very fresh" (1 h of clock skew allowed).
    assert rules.earnings_blackout_reason(_info(-timedelta(minutes=30)), today, 3, now) is None
    assert rules.earnings_blackout_reason(
        _info(-timedelta(hours=1, seconds=1)), today, 3, now) == rules.SKIP_EARNINGS_DATE_UNAVAILABLE
    assert rules.earnings_blackout_reason(
        _info(-timedelta(days=400)), today, 3, now) == rules.SKIP_EARNINGS_DATE_UNAVAILABLE
    # A naive fetched_at is read as UTC.
    naive = {"next_date": None, "fetched_at": (now - timedelta(hours=1)).replace(tzinfo=None).isoformat()}
    assert rules.earnings_blackout_reason(naive, today, 3, now) is None


@pytest.mark.parametrize("queue", [False, True])
def test_earnings_absent_or_stale_symbol_is_withheld(monkeypatch, queue):
    _flags(monkeypatch, queue=queue)
    _filters(monkeypatch, blackout=_N)
    _earnings(monkeypatch, {"OLD": _fresh(_in_days(40), hours_ago=73), "OK": _fresh(_in_days(40))})
    broker, tel = _stack(monkeypatch)
    _run(pd.DataFrame([_row("GONE", "BUY", 0.06, 10.0), _row("OLD", "BUY", 0.05, 10.0),
                       _row("OK", "BUY", 0.04, 10.0)]))
    assert [o.symbol for o in broker.submitted] == ["OK"]
    assert "earnings_date_unavailable=2" in _info_text(tel)


@pytest.mark.parametrize("queue", [False, True])
def test_earnings_store_failure_withholds_every_buy_but_risk_reduce_sells(monkeypatch, queue):
    _flags(monkeypatch, queue=queue)
    _filters(monkeypatch, blackout=_N)
    _earnings(monkeypatch, RuntimeError("database is locked"))
    broker, tel = _stack(monkeypatch, positions=_held())
    df = pd.concat([_exit_and_buy_rows(), pd.DataFrame([_row("TWO", "BUY", 0.04, 10.0)])],
                   ignore_index=True)
    _run(df)
    assert _orders(broker) == [("STP", OrderSide.SELL, 12.0)]
    assert broker.submitted[0].decision_context["close_reason"] == "signal_risk_reduce"
    assert "earnings_date_unavailable=2" in _info_text(tel)
    warned = " ".join(str(a[0]) % a[1:] for a in _warning_args(tel))
    assert "earnings calendar is unavailable" in warned and "database is locked" in warned


def test_earnings_store_construction_failure_also_fails_closed(monkeypatch):
    _flags(monkeypatch)
    _filters(monkeypatch, blackout=_N)
    import data.historical_store as hs

    def _ctor_boom(self, *a, **k):
        raise RuntimeError("unable to open database file")

    monkeypatch.setattr(hs.HistoricalStore, "__init__", _ctor_boom)
    broker, tel = _stack(monkeypatch, positions=_held())
    _run(_exit_and_buy_rows())
    assert _orders(broker) == [("STP", OrderSide.SELL, 12.0)]
    assert "earnings_date_unavailable=1" in _info_text(tel)


def test_fmp_earnings_disabled_logs_one_warning_and_stale_rows_withhold(monkeypatch):
    _flags(monkeypatch)
    _filters(monkeypatch, blackout=_N, fmp=False)
    _earnings(monkeypatch, {"OLD": _fresh(None, hours_ago=200)})
    broker, tel = _stack(monkeypatch)
    _run(pd.DataFrame([_row("OLD", "BUY", 0.05, 10.0)]))
    assert broker.submitted == []
    fmp_warnings = [a for a in _warning_args(tel) if "FMP_EARNINGS_ENABLED" in str(a[0])]
    assert len(fmp_warnings) == 1
    assert "earnings_date_unavailable=1" in _info_text(tel)


def test_fmp_earnings_enabled_logs_no_cause_warning(monkeypatch):
    _flags(monkeypatch)
    _filters(monkeypatch, blackout=_N, fmp=True)
    _earnings(monkeypatch, {"OK": _fresh(_in_days(40))})
    broker, tel = _stack(monkeypatch)
    _run(pd.DataFrame([_row("OK", "BUY", 0.05, 10.0)]))
    assert [o.symbol for o in broker.submitted] == ["OK"]
    assert not tel.warning.called


def test_earnings_store_read_only_for_buy_candidates(monkeypatch):
    _flags(monkeypatch)
    _filters(monkeypatch, blackout=_N)
    calls = []
    _earnings(monkeypatch, {"NEW": _fresh(_in_days(40))}, calls)
    broker, _ = _stack(monkeypatch, positions=_held())
    df = pd.concat([_exit_and_buy_rows(), pd.DataFrame([_row("STP", "BUY", 0.05, 95.0),
                                                        _row("HLD", "HOLD", 0.05, 10.0)])],
                   ignore_index=True)
    _run(df)
    assert calls == [(["NEW"], _today_et().isoformat())]  # not the held STP, not the HOLD row
    assert sorted(o.symbol for o in broker.submitted) == ["NEW", "STP"]


def test_earnings_store_not_read_when_only_the_runup_filter_is_on(monkeypatch):
    _flags(monkeypatch)
    _filters(monkeypatch, runup=0.10)
    _no_observed_blackout(monkeypatch)
    _earnings(monkeypatch, AssertionError("must not be read"))
    broker, tel = _stack(monkeypatch)
    _run(pd.DataFrame([_row("OK", "BUY", 0.05, 10.0, ROC_20=0.05)]))
    assert [o.symbol for o in broker.submitted] == ["OK"]
    assert not tel.warning.called


# ---------------------------------------------------------------------------
# 5. a fresh fetch with no upcoming date (sentinel / past only) is allowed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("queue", [False, True])
def test_earnings_none_listed_is_allowed_and_logged(monkeypatch, queue):
    _flags(monkeypatch, queue=queue)
    _filters(monkeypatch, blackout=_N)
    _earnings(monkeypatch, {"ETF": _fresh(None), "PST": _fresh(None, hours_ago=30)})
    broker, tel = _stack(monkeypatch)
    _run(pd.DataFrame([_row("ETF", "BUY", 0.05, 10.0), _row("PST", "BUY", 0.04, 10.0)]))
    assert [o.symbol for o in broker.submitted] == ["ETF", "PST"]
    text = _info_text(tel)
    assert "earnings_none_listed=2" in text and "ETF, PST" in text
    assert "withheld" not in text


def test_earnings_none_listed_through_the_real_reader(tmp_path, monkeypatch):
    """Sentinel-only and past-only symbols, read by the real
    next_earnings_by_symbol from a tmp DB, are allowed; a near date is not."""
    import data.historical_store as hs
    db = str(tmp_path / "earn.db")
    store = hs.HistoricalStore(db_path=db)
    store.upsert_earnings_events([
        {"symbol": "PST", "event_date": (_today_et() - timedelta(days=40)).isoformat()},
        {"symbol": "NEAR", "event_date": _in_days(1).isoformat()},
    ])
    store.mark_earnings_fetched("ETF")
    real_init = hs.HistoricalStore.__init__
    monkeypatch.setattr(hs.HistoricalStore, "__init__",
                        lambda self, *a, **k: real_init(self, db_path=db, readonly=True))
    _flags(monkeypatch)
    _filters(monkeypatch, blackout=_N)
    broker, tel = _stack(monkeypatch)
    _run(pd.DataFrame([_row("ETF", "BUY", 0.05, 10.0), _row("PST", "BUY", 0.04, 10.0),
                       _row("NEAR", "BUY", 0.03, 10.0), _row("NEVER", "BUY", 0.02, 10.0)]))
    assert [o.symbol for o in broker.submitted] == ["ETF", "PST"]
    text = _info_text(tel)
    assert "earnings_within_blackout=1" in text and "earnings_date_unavailable=1" in text
    assert "earnings_none_listed=2" in text


# ---------------------------------------------------------------------------
# 6. run-up filter
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    (0.1001, "runup_20d_above_max"),
    (0.10, None),
    (0.0999, None),
    (-0.25, None),
    (float("nan"), "runup_20d_unavailable"),
    (float("inf"), "runup_20d_unavailable"),
    (float("-inf"), "runup_20d_unavailable"),
    (None, "runup_20d_unavailable"),
    ("abc", "runup_20d_unavailable"),
    ("0.05", "runup_20d_unavailable"),
    (True, "runup_20d_unavailable"),
])
def test_runup_reason_values(value, expected):
    assert rules.runup_reason({"ROC_20": value}, 0.10) == expected


def test_runup_reason_missing_column_and_off():
    assert rules.runup_reason({"Symbol": "X"}, 0.10) == rules.SKIP_RUNUP_UNAVAILABLE
    assert rules.runup_reason({"ROC_20": 5.0}, 0.0) is None  # 0 = off
    import numpy as np
    assert rules.runup_reason({"ROC_20": np.float64(0.2)}, 0.10) == rules.SKIP_RUNUP_ABOVE_MAX
    assert rules.runup_reason({"ROC_20": np.bool_(True)}, 0.10) == rules.SKIP_RUNUP_UNAVAILABLE


@pytest.mark.parametrize("queue", [False, True])
def test_runup_filter_in_the_orchestrator(monkeypatch, queue):
    _flags(monkeypatch, queue=queue)
    _filters(monkeypatch, runup=0.10)
    broker, tel = _stack(monkeypatch, positions=_held())
    rows = [
        _row("HOT", "BUY", 0.05, 10.0, ROC_20=0.15),
        _row("EQ", "BUY", 0.05, 10.0, ROC_20=0.10),
        _row("NAN", "BUY", 0.05, 10.0, ROC_20=float("nan")),
        _row("STR", "BUY", 0.05, 10.0, ROC_20="n/a"),
        _row("INF", "BUY", 0.05, 10.0, ROC_20=float("inf")),
        _row("STP", "RISK REDUCE", 0.0, 95.0, "Tech", 4.0, ROC_20=0.9),
    ]
    _run(pd.DataFrame(rows))
    assert sorted(_orders(broker)) == sorted([("EQ", OrderSide.BUY, 500.0), ("STP", OrderSide.SELL, 12.0)])
    text = _info_text(tel)
    assert "runup_20d_above_max=1" in text and "runup_20d_unavailable=3" in text


def test_runup_filter_missing_column_withholds_every_buy(monkeypatch):
    _flags(monkeypatch)
    _filters(monkeypatch, runup=0.10)
    broker, tel = _stack(monkeypatch, positions=_held())
    _run(_exit_and_buy_rows())  # no ROC_20 column at all
    assert _orders(broker) == [("STP", OrderSide.SELL, 12.0)]
    assert "runup_20d_unavailable=1" in _info_text(tel)


# ---------------------------------------------------------------------------
# 7. a filtered BUY never spends a daily-cap or sector slot
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("queue", [False, True])
@pytest.mark.parametrize("caps", [dict(entries=1), dict(sector=1)])
def test_runup_filtered_buy_frees_the_cap_slot(monkeypatch, queue, caps):
    _flags(monkeypatch, queue=queue, **caps)
    _filters(monkeypatch, runup=0.10)
    _entries_today(monkeypatch, 0)
    broker, tel = _stack(monkeypatch)
    # HOT ranks first by Kelly Target but is filtered; OK takes the one slot.
    _run(pd.DataFrame([_row("OK", "BUY", 0.04, 10.0, ROC_20=0.02),
                       _row("HOT", "BUY", 0.05, 10.0, ROC_20=0.40),
                       _row("LATE", "BUY", 0.03, 10.0, ROC_20=0.01)]))
    assert [o.symbol for o in broker.submitted] == ["OK"]
    text = _info_text(tel)
    assert "runup_20d_above_max=1" in text
    assert ("daily_entry_cap=1" in text) if "entries" in caps else ("sector_cap=1" in text)


@pytest.mark.parametrize("queue", [False, True])
@pytest.mark.parametrize("caps", [dict(entries=1), dict(sector=1)])
def test_earnings_filtered_buy_frees_the_cap_slot(monkeypatch, queue, caps):
    _flags(monkeypatch, queue=queue, **caps)
    _filters(monkeypatch, blackout=_N)
    _entries_today(monkeypatch, 0)
    _earnings(monkeypatch, {"ERN": _fresh(_in_days(1)), "OK": _fresh(_in_days(60)),
                            "LATE": _fresh(_in_days(60))})
    broker, tel = _stack(monkeypatch)
    _run(pd.DataFrame([_row("OK", "BUY", 0.04, 10.0), _row("ERN", "BUY", 0.05, 10.0),
                       _row("LATE", "BUY", 0.03, 10.0)]))
    assert [o.symbol for o in broker.submitted] == ["OK"]
    text = _info_text(tel)
    assert "earnings_within_blackout=1" in text
    assert ("daily_entry_cap=1" in text) if "entries" in caps else ("sector_cap=1" in text)


def test_both_filters_on_together(monkeypatch):
    _flags(monkeypatch)
    _filters(monkeypatch, blackout=_N, runup=0.10)
    _earnings(monkeypatch, {"ERN": _fresh(_in_days(2)), "HOT": _fresh(_in_days(60)),
                            "OK": _fresh(_in_days(60))})
    broker, tel = _stack(monkeypatch)
    _run(pd.DataFrame([_row("ERN", "BUY", 0.05, 10.0, ROC_20=0.0),
                       _row("HOT", "BUY", 0.05, 10.0, ROC_20=0.5),
                       _row("OK", "BUY", 0.05, 10.0, ROC_20=0.0)]))
    assert [o.symbol for o in broker.submitted] == ["OK"]
    text = _info_text(tel)
    assert "earnings_within_blackout=1" in text and "runup_20d_above_max=1" in text


def test_queue_drain_is_paced_under_the_order_rate_cap(monkeypatch):
    """2026-11-23 wiring: _execute_broker_orders builds the priority queue with
    effective_leak_rate(EXECUTION_QUEUE_LEAK_RATE_PER_SEC, MAX_ORDER_RATE_PER_MIN),
    not the raw 2/s that let the risk gate refuse orders 11+. The queue's
    sleep is stubbed so the test stays fast."""
    import execution.priority_queue as pq

    _flags(monkeypatch, queue=True)
    s = main_orchestrator.settings
    monkeypatch.setattr(s, "EXECUTION_QUEUE_LEAK_RATE_PER_SEC", 2.0, raising=False)
    monkeypatch.setattr(s, "MAX_ORDER_RATE_PER_MIN", 10, raising=False)
    built = []
    real_cls = pq.LeakyBucketPriorityQueue

    async def _no_sleep(_seconds):
        return None

    def _spy(leak_rate_per_sec=2.0, **kw):
        built.append(leak_rate_per_sec)
        return real_cls(leak_rate_per_sec, sleep=_no_sleep, **kw)

    monkeypatch.setattr(pq, "LeakyBucketPriorityQueue", _spy)
    _entries_today(monkeypatch, 0)
    broker, _tel = _stack(monkeypatch, positions=_golden_positions())
    _run(pd.DataFrame(_GOLDEN_ROWS))
    assert built == [pytest.approx(pq.RATE_CAP_HEADROOM * 10 / 60)]
    assert broker.submitted  # the drain still submits


# ---------------------------------------------------------------------------
# Trailing stop and time stop (rule study S5, D2 S5 PR 1): pure evaluators
# ---------------------------------------------------------------------------

def _trail(**kw):
    args = dict(symbol="X", entry_price=100.0, high_water=108.0, price=103.0, entry_atr=2.0,
                current_atr=9.9, multiple=2.5)
    args.update(kw)
    return rules.evaluate_trailing_stop(**args)


def test_trailing_stop_fires_at_mark_minus_k_atr():
    d, why = _trail()
    assert why == "triggered" and d.stop_level == pytest.approx(103.0) and d.high_water == 108.0
    assert d.atr == 2.0 and d.atr_source == rules.ATR_SOURCE_ENTRY and d.price_at_decision == 103.0
    d, why = _trail(price=103.01)
    assert d is None and why == rules.STOP_SKIP_NOT_TRIGGERED


def test_trailing_stop_atr_choice_matches_the_fixed_stop():
    d, _ = _trail(entry_atr=None, current_atr=2.0)
    assert d is not None and d.atr_source == rules.ATR_SOURCE_DASHBOARD
    d, why = _trail(entry_atr=None, current_atr=float("nan"))
    assert d is None and why == rules.STOP_SKIP_ATR_UNAVAILABLE


def test_trailing_stop_level_is_never_below_the_fixed_stop():
    """A mark at (or recorded below) the entry gives exactly the fixed level."""
    for hw in (100.0, 90.0):
        d, _ = _trail(high_water=hw, price=95.0)
        fixed, _ = rules.evaluate_atr_stop(symbol="X", entry_price=100.0, price=95.0, entry_atr=2.0,
                                           current_atr=9.9, multiple=2.5)
        assert d.stop_level == fixed.stop_level == 95.0
    assert _trail(high_water=100.0, price=95.5)[0] is None


@pytest.mark.parametrize("kw,why", [
    ({"entry_price": None}, "entry_price_unavailable"),
    ({"price": float("nan")}, "price_unavailable"),
    ({"price": 49.0}, "implausible_price_ratio"),
    ({"price": 201.0, "high_water": 300.0}, "implausible_price_ratio"),
    ({"high_water": None}, "high_water_unavailable"),
    ({"high_water": float("inf")}, "high_water_unavailable"),
    ({"multiple": 0}, "atr_unavailable"),
    ({"multiple": float("nan")}, "atr_unavailable"),
])
def test_trailing_stop_never_guesses(kw, why):
    d, reason = _trail(**kw)
    assert d is None and reason == why


def test_time_stop_due_counts_nyse_sessions_from_the_entry_session():
    from datetime import date

    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    entry = datetime(2026, 12, 1, 10, 0, tzinfo=et)
    assert rules.time_stop_due(entry, 20) == date(2026, 12, 30)
    # A post-market entry's session 0 is its own ET date (22:00 UTC is 17:00 ET).
    assert rules.time_stop_due(datetime(2026, 11, 25, 22, 0), 20) == date(2026, 12, 24)
    assert rules.time_stop_due(pd.Timestamp("2026-11-25 22:00", tz="UTC"), 20) == date(2026, 12, 24)
    assert rules.time_stop_due("2026-11-25T22:00:00+00:00", 20) == date(2026, 12, 24)
    for bad in (0, -1, None, True, 20.0):
        assert rules.time_stop_due(entry, bad) is None
    for bad in (None, "soon", pd.NaT):
        assert rules.time_stop_due(bad, 20) is None


def test_time_stop_due_unknown_calendar_is_none(monkeypatch):
    import shared.market_hours as mh

    monkeypatch.setattr(mh, "is_nyse_trading_day", lambda d: None)
    assert rules.time_stop_due(datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc), 20) is None
