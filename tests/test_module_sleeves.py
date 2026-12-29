"""tests/test_module_sleeves.py

Paper signal-module sleeves (``execution/module_sleeves.py``): every
registered SignalModule paper-traded as its own long-only top-K sleeve, plus a
random-pick control.

* ids; top-K selection (positives only, ties, NaN, never padded, dispersion,
  max hold); the control's determinism;
* planning / diffing and the gross cap;
* run_module_sleeves against a real file-backed paper ledger: entries with
  their decision snapshot, the session's frozen selection, max-hold exits,
  gates, kill switch, pacing and the step deadline;
* the step: synthetic / abandoned cycles write nothing; scores come from ctx;
* lookahead: targets depend only on this cycle's scores;
* isolation: never bridged, not a model strategy, not counted by the freeze.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List

import numpy as np
import pandas as pd
import pytest

import execution.module_sleeves as ms
from execution.forward_test_sleeves import PlannedOrder, SleeveState, apply_gross_cap
from execution.module_sleeve_ids import (
    CONTROL_SLEEVE_ID,
    is_module_sleeve_strategy,
    is_paper_sleeve_strategy,
    module_of,
    module_sleeve_id,
)
from settings import settings

# Mon 2026-11-23 10:00 ET: inside regular hours (the real risk gate's
# market-hours check reads the order's RiskContext.timestamp).
NOW = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)
SESSION = date(2026, 11, 23)


# ---------------------------------------------------------------------------
# ids
# ---------------------------------------------------------------------------

def test_module_sleeve_ids_round_trip():
    sid = module_sleeve_id("graham_value")
    assert sid == "module/graham_value"
    assert module_of(sid) == "graham_value"
    assert is_module_sleeve_strategy(sid) and is_module_sleeve_strategy(CONTROL_SLEEVE_ID)
    assert is_paper_sleeve_strategy(sid)
    assert is_paper_sleeve_strategy("macd-trend/MACD_LongOnly")
    for other in ("main_pipeline", None, "", "module/", "module/Bad-Name", "manual"):
        assert not is_module_sleeve_strategy(other)
    assert not is_paper_sleeve_strategy("main_pipeline")
    for bad in ("", "Graham", "a-b", "x" * 60):
        with pytest.raises(ValueError):
            module_sleeve_id(bad)


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

def _sel(scores, *, k=3, held=None, session=SESSION, max_hold=10, module="graham_value"):
    return ms.select_top_k(module, scores, k=k, session_date=session, held=held,
                           max_hold_days=max_hold)


def test_top_k_takes_highest_positive_raw_scores():
    sel = _sel({"AAA": 0.9, "BBB": 0.1, "CCC": 0.5, "DDD": -0.8, "EEE": 0.3})
    assert sel.target_symbols == ["AAA", "CCC", "EEE"]
    assert [t["rank"] for t in sel.targets] == [1, 2, 3]
    assert sel.targets[0]["raw_score"] == 0.9
    assert sel.skip is None and sel.n_positive == 4 and sel.n_scored == 5


def test_fewer_positives_hold_fewer_never_padded():
    sel = _sel({"AAA": 0.2, "BBB": 0.0, "CCC": -0.4, "DDD": float("nan")}, k=5)
    assert sel.target_symbols == ["AAA"]


def test_nan_and_non_numeric_scores_are_ignored():
    sel = _sel({"AAA": float("nan"), "BBB": None, "CCC": "x", "DDD": 0.4, "^VIX": 0.9})
    assert sel.target_symbols == ["DDD"]
    assert sel.n_scored == 1


def test_ties_break_deterministically_not_alphabetically():
    scores = {s: 0.5 for s in ("AAA", "BBB", "CCC", "DDD")} | {"EEE": 0.4}
    a = _sel(scores, k=2)
    b = _sel(dict(reversed(list(scores.items()))), k=2)
    assert a.target_symbols == b.target_symbols
    assert set(a.target_symbols) <= {"AAA", "BBB", "CCC", "DDD"}
    expected = sorted(["AAA", "BBB", "CCC", "DDD"],
                      key=lambda s: ms._tiebreak(SESSION, "graham_value", s))[:2]
    assert a.target_symbols == expected


def test_all_zero_or_unmeasured_scores_skip_and_keep_holdings():
    held = {"AAA": datetime(2026, 11, 20, 15)}
    for scores, reason in (({"AAA": 0.0, "BBB": 0.0}, "all scores zero"),
                           ({}, "no scores"), (None, "no scores")):
        sel = _sel(scores, held=held)
        assert sel.skip and reason in sel.skip
        assert sel.target_symbols == ["AAA"] and sel.exit_reasons == {}


def test_no_dispersion_with_more_positives_than_k_is_skipped():
    sel = _sel({s: 0.7 for s in ("AAA", "BBB", "CCC", "DDD")}, k=2)
    assert sel.skip and "dispersion" in sel.skip and sel.targets == []
    # With no more positives than K there is no arbitrary choice: all are held.
    sel = _sel({"AAA": 0.7, "BBB": 0.7}, k=2)
    assert sel.skip is None and sorted(sel.target_symbols) == ["AAA", "BBB"]


def test_no_positive_score_exits_holdings():
    sel = _sel({"AAA": -0.1, "BBB": -0.5}, held={"AAA": datetime(2026, 11, 20, 15)})
    assert sel.targets == [] and sel.exit_reasons == {"AAA": ms.CLOSE_LEFT_TOP_K}


def test_held_name_leaving_top_k_exits():
    sel = _sel({"AAA": 0.9, "BBB": 0.8, "CCC": 0.7, "DDD": 0.1},
               held={"DDD": datetime(2026, 11, 20, 15), "AAA": datetime(2026, 11, 20, 15)})
    assert sel.target_symbols == ["AAA", "BBB", "CCC"]
    assert sel.exit_reasons == {"DDD": ms.CLOSE_LEFT_TOP_K}


def test_max_hold_exits_and_is_not_rebought_that_session():
    entry = datetime(2026, 11, 9, 15)  # Mon 11-09 -> Mon 11-23 = 10 weekdays
    assert ms.held_too_long(entry, SESSION, 10)
    assert not ms.held_too_long(datetime(2026, 11, 10, 15), SESSION, 10)
    assert ms.held_too_long(None, SESSION, 10)  # unknown age: exit, never hold forever
    sel = _sel({"AAA": 0.9, "BBB": 0.8, "CCC": 0.7, "DDD": 0.6}, held={"AAA": entry})
    assert sel.exit_reasons == {"AAA": ms.CLOSE_MAX_HOLD}
    assert sel.target_symbols == ["BBB", "CCC", "DDD"]
    assert [t["rank"] for t in sel.targets] == [1, 2, 3]


def test_control_is_deterministic_score_free_and_keeps_holdings():
    uni = [f"S{i:02d}" for i in range(40)]
    a = ms.select_control(uni, k=5, session_date=SESSION, max_hold_days=10)
    b = ms.select_control(list(reversed(uni)), k=5, session_date=SESSION, max_hold_days=10)
    assert a.target_symbols == b.target_symbols and len(a.targets) == 5
    other = ms.select_control(uni, k=5, session_date=SESSION + timedelta(days=1), max_hold_days=10)
    assert other.target_symbols != a.target_symbols
    held = {"S01": datetime(2026, 11, 20, 15), "ZZZ": datetime(2026, 11, 20, 15),
            "S02": datetime(2026, 11, 2, 15)}
    c = ms.select_control(uni, k=5, session_date=SESSION, held=held, max_hold_days=10)
    assert "S01" in c.target_symbols and len(c.targets) == 5
    assert c.exit_reasons == {"S02": ms.CLOSE_MAX_HOLD, "ZZZ": ms.CLOSE_NOT_IN_UNIVERSE}
    assert "S02" not in c.target_symbols


def test_control_with_no_universe_keeps_holdings():
    held = {"S01": datetime(2026, 11, 20, 15)}
    c = ms.select_control([], k=5, session_date=SESSION, held=held, max_hold_days=10)
    assert c.skip and c.target_symbols == ["S01"]


def test_select_all_covers_registered_modules_and_the_control():
    sels = ms.select_all({"graham_value": {"AAA": 0.5}}, modules=["graham_value", "rsi_extremes"],
                         held_by_sleeve={}, k=5, session_date=SESSION, max_hold_days=10)
    assert set(sels) == {"module/graham_value", "module/rsi_extremes", CONTROL_SLEEVE_ID}
    assert sels["module/rsi_extremes"].skip == "no scores this cycle"
    assert sels[CONTROL_SLEEVE_ID].target_symbols == ["AAA"]


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

def _st(qty, px, entry_px=None, est=False):
    entry_px = px if entry_px is None else entry_px
    return SleeveState(held_qty=qty, avg_entry_price=entry_px, market_value=qty * px,
                       unrealized_pl=(px - entry_px) * qty, mark_is_estimated=est)


def test_plan_sells_leavers_and_buys_equal_weight():
    sel = _sel({"AAA": 0.9, "BBB": 0.8, "CCC": 0.1}, k=2,
               held={"CCC": datetime(2026, 11, 20, 15)})
    plan = ms.plan_module_sleeve(sel, {"CCC": _st(3.0, 100.0, 90.0)}, realized_pnl=-30.0,
                                 quotes={"AAA": 50.0, "BBB": 200.0}, sleeve_cash=1500.0, k=2,
                                 session_date=SESSION)
    # equity = 1500 - 30 + 30 unrealized = 1500 -> 750 per name
    assert plan.sleeve_equity == pytest.approx(1500.0)
    sells = [o for o in plan.orders if o.closing]
    buys = [o for o in plan.orders if not o.closing]
    assert [(o.symbol, o.side, o.qty, o.meta["close_reason"]) for o in sells] == [
        ("CCC", "sell", 3.0, ms.CLOSE_LEFT_TOP_K)]
    assert [(o.symbol, o.qty) for o in buys] == [("AAA", 15.0), ("BBB", 3.75)]
    assert buys[0].meta == {"rank": 1, "raw_score": 0.9, "k": 2,
                            "session_date": "2026-11-23", "n_positive": 3}


def test_plan_held_target_is_not_resized_and_no_quote_is_noted():
    sel = _sel({"AAA": 0.9, "BBB": 0.8}, k=2, held={"AAA": datetime(2026, 11, 20, 15)})
    plan = ms.plan_module_sleeve(sel, {"AAA": _st(1.0, 100.0)}, realized_pnl=0.0,
                                 quotes={}, sleeve_cash=1500.0, k=2, session_date=SESSION)
    assert plan.orders == [] and plan.notes == ["BBB: no live quote"]


def test_plan_new_buys_never_exceed_free_sleeve_cash():
    """Kept names that appreciated leave less than equity / k free: the new buy is
    capped at the free cash, so the sleeve never holds more than its equity."""
    held_t = datetime(2026, 11, 20, 15)
    scores = {"AAA": 0.9, "BBB": 0.8, "CCC": 0.7, "DDD": 0.6, "EEE": 0.5}
    sel = _sel(scores, k=5, held={s: held_t for s in ("AAA", "BBB", "CCC", "DDD")})
    # 4 names bought at 300, now 360: 1440 market value, +240 unrealized.
    pos = {s: _st(1.0, 360.0, 300.0) for s in ("AAA", "BBB", "CCC", "DDD")}
    plan = ms.plan_module_sleeve(sel, pos, realized_pnl=-240.0, quotes={"EEE": 10.0},
                                 sleeve_cash=1500.0, k=5, session_date=SESSION)
    # equity = 1500 - 240 + 240 = 1500 -> equity / k = 300, but only 60 is free.
    buys = [o for o in plan.orders if not o.closing]
    assert [(o.symbol, o.qty) for o in buys] == [("EEE", 6.0)]
    assert 1440.0 + 6.0 * 10.0 <= plan.sleeve_equity + 1e-9


def test_plan_no_free_cash_skips_new_entries():
    held_t = datetime(2026, 11, 20, 15)
    sel = _sel({"AAA": 0.9, "BBB": 0.8}, k=2, held={"AAA": held_t})
    plan = ms.plan_module_sleeve(sel, {"AAA": _st(1.0, 2000.0, 1500.0)}, realized_pnl=-500.0,
                                 quotes={"BBB": 10.0}, sleeve_cash=1500.0, k=2, session_date=SESSION)
    assert plan.orders == [] and "no free sleeve cash" in plan.skip


def test_plan_estimated_mark_blocks_new_entries_but_not_exits():
    sel = _sel({"AAA": 0.9}, k=2, held={"ZZZ": datetime(2026, 11, 20, 15),
                                         "YYY": datetime(2026, 11, 20, 15)})
    plan = ms.plan_module_sleeve(sel, {"ZZZ": _st(1.0, 10.0, est=True), "YYY": _st(1.0, 10.0)},
                                 realized_pnl=0.0, quotes={"AAA": 10.0}, sleeve_cash=1500.0,
                                 k=2, session_date=SESSION)
    assert all(o.closing for o in plan.orders) and len(plan.orders) == 2
    assert "estimated" in plan.skip


def test_gross_cap_with_per_symbol_prices():
    sel_a = _sel({"AAA": 0.9, "BBB": 0.8}, k=2)
    plan = ms.plan_module_sleeve(sel_a, {}, realized_pnl=0.0, quotes={"AAA": 10.0, "BBB": 10.0},
                                 sleeve_cash=1000.0, k=2, session_date=SESSION)
    close = PlannedOrder("module/x", "sell", 10.0, False, True, 0.0, symbol="CCC")
    plan.orders.insert(0, close)
    px = {"AAA": 10.0, "BBB": 10.0, "CCC": 20.0}
    # 900 held, cap 1300: the close frees 200 -> 700; AAA (500) fits, BBB does not.
    apply_gross_cap([plan], current_gross=900.0, cap=1300.0, price=lambda o: px[o.symbol],
                    cap_name="MODULE_SLEEVE_MAX_ACCOUNT_FRACTION")
    assert [(o.symbol, o.closing) for o in plan.orders] == [("CCC", True), ("AAA", False)]
    assert "MODULE_SLEEVE_MAX_ACCOUNT_FRACTION" in plan.skip
    # A non-finite price drops new exposure (its cost is unknown).
    plan2 = ms.plan_module_sleeve(sel_a, {}, realized_pnl=0.0, quotes={"AAA": 10.0, "BBB": 10.0},
                                  sleeve_cash=1000.0, k=2, session_date=SESSION)
    apply_gross_cap([plan2], current_gross=0.0, cap=1e9, price=lambda o: float("nan"))
    assert plan2.orders == []


# ---------------------------------------------------------------------------
# Running against a real (file-backed) paper ledger
# ---------------------------------------------------------------------------

class _FakeBroker:
    """FMPPaperBroker's ledger path: fills at the symbol's quote and records
    the decision context like the real broker does."""

    def __init__(self, quotes: Dict[str, float], store: Any = None):
        from data.paper_account_store import PaperAccountStore
        import tempfile

        self.store = store if store is not None else PaperAccountStore(
            f"sqlite:///{tempfile.mkdtemp(prefix='module_sleeves_')}/paper.db")
        self.quotes = dict(quotes)
        self.submitted: List[Any] = []

    async def get_live_quote_price(self, symbol):
        return self.quotes.get(symbol)

    async def get_open_positions(self):
        out = []
        for p in self.store.get_open_positions():
            px = self.quotes.get(p.symbol.upper(), p.avg_entry_price)
            out.append(dataclasses.replace(
                p, market_value=p.qty * px, unrealized_pl=(px - p.avg_entry_price) * p.qty,
                mark_is_estimated=False))
        return out

    async def get_account(self):
        return self.store.get_account()

    async def submit_order(self, intent):
        from execution.broker_base import OrderResult, OrderStatus
        from execution.trade_context import apply_fill_kwargs

        self.submitted.append(intent)
        px = self.quotes[intent.symbol]
        ok = self.store.apply_fill(
            client_order_id=intent.client_order_id, symbol=intent.symbol,
            side=intent.side.value, qty=intent.qty, fill_price=px,
            strategy_id=intent.strategy_id,
            **apply_fill_kwargs(getattr(intent, "decision_context", None)))
        return OrderResult(intent.client_order_id, "b1",
                           OrderStatus.FILLED if ok else OrderStatus.REJECTED,
                           filled_qty=intent.qty if ok else 0.0, filled_avg_price=px)


class _Pacer:
    def __init__(self):
        self.calls = 0

    async def wait_for_slot(self):
        self.calls += 1


@pytest.fixture
def paper_env(monkeypatch):
    monkeypatch.setattr(settings, "MODULE_SLEEVES_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "ADVISORY_ONLY", False, raising=False)
    monkeypatch.setattr(settings, "PAPER_TRADING", True, raising=False)
    monkeypatch.setattr(settings, "MODULE_SLEEVE_TOP_K", 2, raising=False)
    monkeypatch.setattr(settings, "MODULE_SLEEVE_CASH", 1000.0, raising=False)
    monkeypatch.setattr(settings, "MODULE_SLEEVE_MAX_HOLD_DAYS", 10, raising=False)
    monkeypatch.setattr(settings, "MODULE_SLEEVE_MAX_ACCOUNT_FRACTION", 0.40, raising=False)
    monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", True, raising=False)
    monkeypatch.setattr(settings, "MAX_ORDER_RATE_PER_MIN", 100, raising=False)
    monkeypatch.setattr(settings, "RISK_GATE_ENFORCE_MARKET_HOURS", True, raising=False)
    monkeypatch.setattr("execution.broker_selection.resolve_broker_backend", lambda: "fmp_paper")
    monkeypatch.setattr("execution.kill_switch.GlobalKillSwitch.is_active",
                        lambda self, *a, **k: False, raising=False)
    _freeze_store_clock(monkeypatch, NOW)
    yield


def _freeze_store_clock(monkeypatch, when: datetime) -> None:
    import data.paper_account_store as pas

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return when if tz is not None else when.replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return when.replace(tzinfo=None)

    monkeypatch.setattr(pas, "datetime", _Frozen)


def _macro():
    from dto_models import MacroEconomicDTO

    return MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0)


QUOTES = {"AAA": 50.0, "BBB": 100.0, "CCC": 25.0, "DDD": 20.0, "EEE": 10.0}
SCORES = {"scores": {
    "graham_value": {"AAA": 0.9, "BBB": 0.5, "CCC": -0.2, "DDD": 0.1, "EEE": 0.0},
    "rsi_extremes": {"AAA": 0.0, "BBB": 0.0, "CCC": 0.0, "DDD": 0.0, "EEE": 0.0},
}}


def _run(broker, *, scores=SCORES, now=NOW, output_dir=None, **kw) -> ms.ModuleSleeveReport:
    kw.setdefault("pacer", _Pacer())
    kw.setdefault("modules", ["graham_value", "rsi_extremes"])
    return asyncio.run(ms.run_module_sleeves(
        scores_payload=scores, macro_dto=_macro(), now=now, broker=broker,
        market_open=lambda _n: True, output_dir=output_dir, **kw))


def _held(broker) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = {}
    for p in broker.store.get_open_positions():
        out.setdefault(p.strategy_id, {})[p.symbol] = p.qty
    return out


def test_run_buys_each_sleeves_top_k_with_its_decision_snapshot(paper_env, tmp_path):
    broker = _FakeBroker(QUOTES)
    pacer = _Pacer()
    report = _run(broker, output_dir=tmp_path, pacer=pacer)
    assert report.ran, report.reason
    held = _held(broker)
    # K=2, $1000 sleeve -> $500 a name at the quote.
    assert held["module/graham_value"] == {"AAA": 10.0, "BBB": 5.0}
    assert "module/rsi_extremes" not in held  # all-zero scores: skipped, nothing bought
    assert len(held[CONTROL_SLEEVE_ID]) == 2
    assert set(held[CONTROL_SLEEVE_ID]) <= set(QUOTES)
    rows = {s["strategy_id"]: s for s in report.sleeves}
    assert rows["module/rsi_extremes"]["skip"] == "all scores zero or unmeasured"
    assert pacer.calls == len(broker.submitted) == 4
    assert report.skipped_risk_checks == ["hmm_regime", "macro_kill_switch"]

    from data.paper_account_store import PaperPosition
    from data.paper_account_store import session_scope

    with session_scope(broker.store.Session) as s:
        snap_id = (s.query(PaperPosition.entry_snapshot_id)
                   .filter(PaperPosition.strategy_id == "module/graham_value",
                           PaperPosition.symbol == "AAA").scalar())
    snap = broker.store.get_entry_snapshot(snap_id)
    assert snap["provenance_tag"] == "module_sleeve:graham_value"
    ind = json.loads(snap["key_indicators_json"])
    assert ind == {"module": "graham_value", "strategy_id": "module/graham_value", "rank": 1,
                   "raw_score": 0.9, "k": 2, "session_date": "2026-11-23", "n_positive": 3}
    # The frozen selection was written (persist allowed) and is valid JSON.
    raw = json.loads(ms.targets_path(tmp_path).read_text())
    assert raw["session_date"] == "2026-11-23"
    assert raw["selections"]["module/graham_value"]["targets"][0]["symbol"] == "AAA"


def test_later_cycle_reuses_the_frozen_selection(paper_env, tmp_path):
    broker = _FakeBroker(QUOTES)
    _run(broker, output_dir=tmp_path)
    ms.write_targets_file(_run(broker, output_dir=tmp_path), tmp_path)
    n = len(broker.submitted)
    flipped = {"scores": {"graham_value": {"CCC": 0.9, "DDD": 0.8, "AAA": -1.0, "BBB": -1.0}}}
    report = _run(broker, scores=flipped, output_dir=tmp_path)
    assert report.ran and report.selection_reused
    assert len(broker.submitted) == n  # nothing new: the session's targets are held
    assert _held(broker)["module/graham_value"] == {"AAA": 10.0, "BBB": 5.0}


def test_unfilled_target_is_retried_next_cycle(paper_env, tmp_path):
    quotes = dict(QUOTES)
    broker = _FakeBroker({k: v for k, v in quotes.items() if k != "BBB"})
    r1 = _run(broker, output_dir=tmp_path)
    row = next(s for s in r1.sleeves if s["strategy_id"] == "module/graham_value")
    assert "BBB: no live quote" in row["notes"]
    broker.quotes = quotes
    _run(broker, output_dir=tmp_path)
    assert _held(broker)["module/graham_value"] == {"AAA": 10.0, "BBB": 5.0}


def test_next_session_exits_leavers_and_max_hold(paper_env, monkeypatch, tmp_path):
    broker = _FakeBroker(QUOTES)
    _run(broker, output_dir=tmp_path)
    later = NOW + timedelta(days=14)  # Mon 12-07: 10 weekdays after entry
    _freeze_store_clock(monkeypatch, later)
    scores = {"scores": {"graham_value": {"AAA": 0.9, "BBB": -0.5, "CCC": 0.8, "DDD": 0.7}}}
    report = _run(broker, scores=scores, now=later, output_dir=tmp_path)
    assert report.ran and not report.selection_reused
    row = next(s for s in report.sleeves if s["strategy_id"] == "module/graham_value")
    reasons = {o["symbol"]: o.get("close_reason") for o in row["orders"] if o["side"] == "sell"}
    assert reasons == {"AAA": ms.CLOSE_MAX_HOLD, "BBB": ms.CLOSE_MAX_HOLD}
    assert _held(broker)["module/graham_value"] == {"CCC": 20.0, "DDD": 25.0}
    closed = {t["symbol"]: t for t in broker.store.get_full_closed_trades()
              if t["strategy_id"] == "module/graham_value"}
    assert set(closed) == {"AAA", "BBB"}


@pytest.mark.parametrize("setting,value,needle", [
    ("MODULE_SLEEVES_ENABLED", False, "MODULE_SLEEVES_ENABLED"),
    ("ADVISORY_ONLY", True, "ADVISORY_ONLY"),
])
def test_gates_place_nothing(paper_env, monkeypatch, setting, value, needle):
    monkeypatch.setattr(settings, setting, value, raising=False)
    broker = _FakeBroker(QUOTES)
    report = _run(broker)
    assert not report.ran and needle in report.reason and broker.submitted == []


def test_going_live_closed_market_and_no_scores_place_nothing(paper_env, monkeypatch, tmp_path):
    broker = _FakeBroker(QUOTES)
    report = asyncio.run(ms.run_module_sleeves(
        scores_payload=SCORES, now=NOW, broker=broker, market_open=lambda _n: False))
    assert report.reason == "US market closed"
    report = _run(broker, scores=None, output_dir=tmp_path)
    assert report.reason == "no per-module scores this cycle"
    assert not ms.targets_path(tmp_path).exists()
    monkeypatch.setattr("execution.broker_selection.resolve_broker_backend", lambda: None)
    report = _run(broker)
    assert "going live" in report.reason
    assert broker.submitted == []


def test_kill_switch_stops_every_order(paper_env, monkeypatch):
    monkeypatch.setattr("execution.kill_switch.GlobalKillSwitch.is_active",
                        lambda self, *a, **k: True, raising=False)
    broker = _FakeBroker(QUOTES)
    report = _run(broker)
    orders = [o for s in report.sleeves for o in s["orders"]]
    assert orders and broker.submitted == []
    assert orders[0]["status"] == "kill_switch"
    assert all(o["status"] in ("kill_switch", "skipped") for o in orders)


def test_risk_gate_market_hours_still_applies(paper_env):
    broker = _FakeBroker(QUOTES)
    evening = datetime(2026, 11, 23, 22, 0, tzinfo=timezone.utc)
    report = _run(broker, now=evening)
    assert report.ran and broker.submitted == []
    assert all(o["status"] == "error" for s in report.sleeves for o in s["orders"])


def test_deadline_defers_the_rest(paper_env):
    ticks = iter([0.0] + [0.0] * 3 + [1000.0] * 100)
    broker = _FakeBroker(QUOTES)
    report = _run(broker, clock=lambda: next(ticks), deadline_s=500.0)
    assert report.ran and report.deferred > 0
    deferred = [o for s in report.sleeves for o in s["orders"] if o["status"] == "deferred"]
    assert len(deferred) == report.deferred


def test_each_order_is_judged_at_its_own_time(paper_env, monkeypatch):
    seen: List[datetime] = []
    from execution.order_manager import OrderManager

    orig = OrderManager.submit_order_with_idempotency

    async def _spy(self, intent, *, timestamp=None, risk_context=None):
        seen.append(risk_context.timestamp)
        return await orig(self, intent, timestamp=timestamp, risk_context=risk_context)

    monkeypatch.setattr(OrderManager, "submit_order_with_idempotency", _spy)
    t = iter(float(i) for i in range(1000))
    _run(_FakeBroker(QUOTES), clock=lambda: next(t))
    assert len(seen) == 4 and seen == sorted(seen) and len(set(seen)) == 4
    assert seen[0] > NOW


def test_gross_cap_limits_new_module_exposure(paper_env, monkeypatch):
    # Account equity $1M (FMP_PAPER_STARTING_CASH, since 2026-11-25) x 0.001 =
    # $1000: room for two $500 entries only.
    assert settings.FMP_PAPER_STARTING_CASH == 1_000_000.0
    monkeypatch.setattr(settings, "MODULE_SLEEVE_MAX_ACCOUNT_FRACTION", 0.001, raising=False)
    broker = _FakeBroker(QUOTES)
    _run(broker)
    total = sum(q * QUOTES[s] for d in _held(broker).values() for s, q in d.items())
    assert total <= 1000.0 + 1e-6 and len(broker.submitted) == 2


def test_dry_run_places_no_fill(paper_env):
    broker = _FakeBroker(QUOTES)
    _run(broker, dry_run=True)
    assert broker.submitted == [] and broker.store.get_open_positions() == []


# ---------------------------------------------------------------------------
# The step and the scores it reads
# ---------------------------------------------------------------------------

class _Ctx:
    def __init__(self, extras):
        self.context_extras = extras
        self.macro_dto = None
        self.force_account = False
        self.tech_raw: Dict[str, Any] = {}


@pytest.mark.parametrize("extras", [{"data_is_synthetic": True}])
def test_step_skips_a_synthetic_cycle(monkeypatch, tmp_path, extras):
    from pipeline.production_steps import ModuleSleeveStep

    called = []

    async def _never(**k):
        called.append(k)

    monkeypatch.setattr(ms, "run_module_sleeves", _never)
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path, raising=False)
    asyncio.run(ModuleSleeveStep().run(_Ctx(dict(extras, signal_module_scores=SCORES))))
    assert called == [] and not ms.targets_path(tmp_path).exists()


def test_step_abandoned_mid_run_writes_nothing(paper_env, monkeypatch, tmp_path):
    """The persist gate is re-checked before every write: a cycle abandoned
    after the step started writes neither the frozen selection nor the report."""
    from pipeline import production_steps as ps

    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path, raising=False)
    state = {"n": 0}

    def _should_persist(ctx):
        state["n"] += 1
        return state["n"] == 1  # only the step's entry check passes

    monkeypatch.setattr(ps, "should_persist", _should_persist)
    broker = _FakeBroker(QUOTES)
    real = ms.run_module_sleeves

    async def _with_fakes(**k):
        return await real(**dict(k, broker=broker, now=NOW, market_open=lambda _n: True,
                                 pacer=_Pacer(), modules=["graham_value"]))

    monkeypatch.setattr(ms, "run_module_sleeves", _with_fakes)
    ctx = _Ctx({"signal_module_scores": SCORES})
    asyncio.run(ps.ModuleSleeveStep().run(ctx))
    assert ctx.context_extras["module_sleeves"]["ran"]
    assert not (tmp_path / ms.TARGETS_DIRNAME).exists()
    assert broker.submitted == []  # an abandoned cycle places no paper order either


def test_step_passes_only_the_cycle_scores(monkeypatch, tmp_path):
    from pipeline import production_steps as ps

    seen = {}

    async def _capture(**k):
        seen.update(k)
        return ms.ModuleSleeveReport(False, "test", NOW.isoformat())

    monkeypatch.setattr(ms, "run_module_sleeves", _capture)
    monkeypatch.setattr(ps, "should_persist", lambda ctx: True)
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path, raising=False)
    asyncio.run(ps.ModuleSleeveStep().run(_Ctx({"signal_module_scores": SCORES})))
    assert seen["scores_payload"] is SCORES
    assert "bars_by_symbol" not in seen  # no price history reaches selection


def test_publish_module_scores_reads_the_vectorized_outputs(monkeypatch):
    from pipeline import production_steps as ps
    from signals.registry import global_registry

    class _Out:
        def __init__(self, score):
            self.score = score

    monkeypatch.setattr(global_registry, "last_pre_compute_skipped", {"news_catalyst"},
                        raising=False)
    vec = {
        "aaa": (None, None, None, None, {"graham_value": _Out(0.4), "news_catalyst": _Out(0.0),
                                         "rsi_extremes": _Out(float("nan"))}),
        "BBB": (None, None, None, None, {"graham_value": _Out(-0.2)}),
        "CCC": ("not", "a", "tuple"),
    }

    class _C:
        context_extras: Dict[str, Any] = {}
        dashboard_df = pd.DataFrame()

    c = _C()
    c.context_extras = {}
    ps._publish_module_scores(c, vec)
    payload = c.context_extras[ps._SIGNAL_MODULE_SCORES_KEY]
    assert payload["scores"] == {"graham_value": {"AAA": 0.4, "BBB": -0.2}}
    assert c.dashboard_df.attrs[ps._SIGNAL_MODULE_SCORES_KEY] is payload
    c2 = _C()
    c2.context_extras = {}
    ps._publish_module_scores(c2, {})
    assert ps._SIGNAL_MODULE_SCORES_KEY not in c2.context_extras


def test_run_pipeline_step_lifts_the_scores_key():
    import inspect

    from pipeline import production_steps as ps

    src = inspect.getsource(ps.RunPipelineStep)
    assert "_SIGNAL_MODULE_SCORES_KEY" in src


# ---------------------------------------------------------------------------
# Lookahead
# ---------------------------------------------------------------------------

def test_targets_depend_only_on_this_cycles_scores(paper_env, tmp_path):
    """Selection reads the cycle's scores, the holdings and the session date --
    no bars. Perturbing every bar (incl. future-dated ones) on the context the
    step receives leaves the targets bit-identical."""
    def _bars(seed):
        idx = pd.bdate_range("2026-01-01", "2026-12-31")  # runs past NOW
        rng = np.random.RandomState(seed)
        return {s: pd.DataFrame({"Close": 50 + rng.randn(len(idx)).cumsum()}, index=idx)
                for s in QUOTES}

    import unittest.mock as um

    from pipeline import production_steps as ps

    def _selection_for(seed: int) -> str:
        broker = _FakeBroker(QUOTES)
        captured = {}
        real = ms.run_module_sleeves

        async def _with_fakes(**k):
            r = await real(**dict(k, broker=broker, now=NOW, market_open=lambda _n: True,
                                  pacer=_Pacer(), modules=["graham_value", "rsi_extremes"],
                                  output_dir=None))
            captured["r"] = r
            return r

        with um.patch.object(ms, "run_module_sleeves", _with_fakes), \
                um.patch.object(ps, "should_persist", lambda ctx: True):
            ctx = _Ctx({"signal_module_scores": SCORES})
            ctx.tech_raw = _bars(seed)
            asyncio.run(ps.ModuleSleeveStep().run(ctx))
        assert captured["r"].ran
        return json.dumps(captured["r"].selections, sort_keys=True)

    out = [_selection_for(seed) for seed in (1, 2)]
    assert out[0] == out[1]


def test_control_draw_ignores_later_sessions():
    uni = [f"S{i:02d}" for i in range(30)]
    a = ms.select_control(uni, k=5, session_date=SESSION, max_hold_days=10)
    b = ms.select_control(uni + ["LATER"], k=5, session_date=SESSION, max_hold_days=10)
    assert a.target_symbols == ms.select_control(uni, k=5, session_date=SESSION,
                                                 max_hold_days=10).target_symbols
    assert ms.control_seed(SESSION) == ms.control_seed(date(2026, 11, 23))
    assert len(b.targets) == 5


# ---------------------------------------------------------------------------
# Isolation from main_pipeline
# ---------------------------------------------------------------------------

def test_module_sleeve_trades_never_reach_the_transactions_ledger(monkeypatch):
    monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True, raising=False)
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore("sqlite:///:memory:")
    sid = "module/graham_value"
    assert store.apply_fill(client_order_id="m1", symbol="AAA", side="buy", qty=2.0,
                            fill_price=50.0, strategy_id=sid)
    assert store.apply_fill(client_order_id="m2", symbol="AAA", side="sell", qty=2.0,
                            fill_price=55.0, strategy_id=sid)
    [trade] = store.get_full_closed_trades()
    assert trade["strategy_id"] == sid and trade.get("bridge_status") != "bridged"
    if store._transactions_store is not None:
        assert store._transactions_store.closed_trades_df().empty


def test_bridge_exclusion_names_the_module_sleeve():
    from data.paper_account_store import PaperAccountStore

    class _Pos:
        strategy_id = "module/control_random"
        symbol = "AAA"

    reason = PaperAccountStore._bridge_exclusion_reason(_Pos())
    assert reason and "signal-module sleeve" in reason


def test_module_sleeves_are_not_model_strategies():
    from execution.model_trade_policy import filter_model_trades, is_model_strategy

    assert not is_model_strategy("module/graham_value")
    assert not is_model_strategy(CONTROL_SLEEVE_ID)
    df = pd.DataFrame({"strategy_id": ["main_pipeline", "module/graham_value", CONTROL_SLEEVE_ID],
                       "symbol": ["AAA", "BBB", "CCC"], "trade_id": [1, 2, 3],
                       "entry_ts": ["2026-11-20T15:00:00"] * 3})
    kept = filter_model_trades(df, strategy_col="strategy_id", ledger="paper")
    assert list(kept["strategy_id"]) == ["main_pipeline"]


def test_freeze_count_ignores_module_sleeves():
    from scripts.feature_freeze_status import pipeline_owned

    trades = [{"strategy_id": "main_pipeline", "trade_id": 1},
              {"strategy_id": "module/graham_value", "trade_id": 2},
              {"strategy_id": CONTROL_SLEEVE_ID, "trade_id": 3}]
    counted, _ = pipeline_owned(trades)
    assert [t["trade_id"] for t in counted] == [1]


def test_main_pipeline_risk_context_excludes_module_sleeves():
    import inspect

    import main_orchestrator

    from types import SimpleNamespace

    from execution.module_sleeve_ids import CONTROL_SLEEVE_ID, main_pipeline_risk_positions

    src = inspect.getsource(main_orchestrator._execute_broker_orders)
    assert "open_positions=main_pipeline_risk_positions(open_pos)" in src
    book = [SimpleNamespace(strategy_id=s) for s in
            ("main_pipeline", "module/momentum", CONTROL_SLEEVE_ID, "Manual Trade")]
    assert [p.strategy_id for p in main_pipeline_risk_positions(book)] == ["main_pipeline", "Manual Trade"]
    own = "own_pos = [p for p in open_pos if p.strategy_id == PIPELINE_STRATEGY_ID]"
    assert own in src


# ---------------------------------------------------------------------------
# Opus API audit f0643 (2026-11-30): the abandon / deadline gate is re-checked
# AFTER the rate-limit wait (up to a minute), right before submission. Before,
# it ran only before the wait, so a cycle abandoned (or out of time) during it
# still placed the paper order.
# ---------------------------------------------------------------------------
class _AbandoningPacer:
    """The cycle is abandoned while the order waits for its rate slot."""

    def __init__(self, state):
        self.state = state

    async def wait_for_slot(self):
        self.state["live"] = False


class _ClockJumpPacer:
    """The step deadline runs out while the order waits for its rate slot."""

    def __init__(self, clock_state):
        self.clock_state = clock_state

    async def wait_for_slot(self):
        self.clock_state["t"] += 1000.0


def test_cycle_abandoned_during_rate_wait_places_nothing(paper_env):
    broker = _FakeBroker(QUOTES)
    state = {"live": True}
    report = _run(broker, pacer=_AbandoningPacer(state), may_persist=lambda: state["live"])
    assert broker.submitted == []
    statuses = [r["status"] for s in report.sleeves for r in s["orders"]]
    errors = {r["error"] for s in report.sleeves for r in s["orders"]}
    assert statuses and set(statuses) == {"skipped"}
    assert errors == {"cycle abandoned"}


def test_deadline_passed_during_rate_wait_defers_the_order(paper_env):
    broker = _FakeBroker(QUOTES)
    clk = {"t": 0.0}
    report = _run(broker, pacer=_ClockJumpPacer(clk), clock=lambda: clk["t"], deadline_s=500.0)
    assert broker.submitted == []
    statuses = {r["status"] for s in report.sleeves for r in s["orders"]}
    assert statuses == {"deferred"}
    assert report.deferred >= 1


# ---------------------------------------------------------------------------
# sw111: missing macro data keeps the macro kill switch on for module orders
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("gate_enabled", [True, False])
def test_missing_macro_data_keeps_the_macro_check_for_module_sleeves(
        paper_env, monkeypatch, tmp_path, gate_enabled):
    from dto_models import MacroEconomicDTO

    monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", gate_enabled, raising=False)
    nan = float("nan")
    unavailable = MacroEconomicDTO(yield_curve_10y_2y=nan, high_yield_oas=nan, inflation_rate=nan,
                                   vix_value=nan, sahm_rule_indicator=nan, data_unavailable=True)
    broker = _FakeBroker(QUOTES)
    report = asyncio.run(ms.run_module_sleeves(
        scores_payload=SCORES, macro_dto=unavailable, now=NOW, broker=broker,
        market_open=lambda _n: True, output_dir=tmp_path, pacer=_Pacer(),
        modules=["graham_value", "rsi_extremes"]))
    assert report.skipped_risk_checks == ["hmm_regime"]
    assert _held(broker) == {}  # every BUY refused by the macro kill switch
