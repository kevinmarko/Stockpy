"""Tests for execution/lab_sleeves.py and LabSleeveStep (paper lab C1 PR 3).

The lab sleeves trade only the separate paper-lab ledger, toward the frozen
target books, at the first regular-hours cycle of a fill day, from
PAPER_LAB_START_DATE, under the safety stops. No network: the broker is a fake
that fills at fixed quotes; the lab DB and OUTPUT_DIR are the root conftest's
per-test ones.
"""
from __future__ import annotations

import ast
import asyncio
import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from execution import lab_eligibility as le
from execution import lab_safety_stops as ss
from execution import lab_sleeves as ls_mod
from execution.broker_base import AccountSnapshot, OrderResult, OrderStatus, PositionSnapshot
from settings import settings

LOSERS = "lab/l5_short_term_reversal/losers"
EW = "lab/control/equal_weight"
FILL = date(2027, 1, 4)
NOW = datetime(2027, 1, 4, 15, 30, tzinfo=timezone.utc)  # 10:30 ET, the first fill day
REPO = Path(__file__).resolve().parent.parent


class FakeLabStore:
    ledger = "lab"

    def __init__(self, broker):
        self.broker = broker

    def closed_trade_stats_by_strategy(self, ids):
        return {sid: {"realized_pnl": v} for sid, v in self.broker.realized.items() if sid in ids}

    def corporate_action_income_by_strategy(self, ids):
        return {}


class FakeLabBroker:
    """Fills every order at its fixed quote; keeps positions per (sleeve, symbol)."""

    def __init__(self, quotes, cash=100_000.0):
        self.quotes = dict(quotes)
        self.cash = cash
        self.pos = {}       # (sid, sym) -> [qty, avg]
        self.realized = {}
        self.orders = []
        self.store = FakeLabStore(self)
        self.reject = set()
        self.mark_calls = []   # every call that would MARK the lab book at live quotes
        self.quote_calls = []

    async def get_live_quote_price(self, sym):
        self.quote_calls.append(sym)
        return self.quotes.get(sym)

    async def get_account_and_positions(self):
        # Like FmpPaperBroker: ONE mark, the two agree. Subclasses override the two reads.
        self.mark_calls.append("both")
        return await self._account(), await self._positions()

    async def _account(self):
        return await self.get_account()

    async def _positions(self):
        return await self.get_open_positions()

    async def get_open_positions(self):
        out = []
        for (sid, sym), (q, avg) in self.pos.items():
            if q > 0:
                px = self.quotes.get(sym, avg)
                out.append(PositionSnapshot(sym, q, avg, q * px, q * (px - avg), strategy_id=sid))
        return out

    async def get_account(self):
        mv = sum(q * self.quotes.get(s, a) for (_sid, s), (q, a) in self.pos.items())
        return AccountSnapshot(equity=self.cash + mv, cash=self.cash, buying_power=self.cash)

    async def submit_order(self, intent):
        self.orders.append(intent)
        if intent.symbol in self.reject:
            return OrderResult(intent.client_order_id, None, OrderStatus.REJECTED, error_message="stale quote")
        px = self.quotes[intent.symbol]
        key = (intent.strategy_id, intent.symbol)
        q, avg = self.pos.get(key, [0.0, 0.0])
        if intent.side.value == "buy":
            nq = q + intent.qty
            self.pos[key] = [nq, (q * avg + intent.qty * px) / nq]
            self.cash -= intent.qty * px
        else:
            self.pos[key] = [q - intent.qty, avg]
            self.cash += intent.qty * px
            self.realized[intent.strategy_id] = self.realized.get(intent.strategy_id, 0.0) + intent.qty * (px - avg)
        return OrderResult(intent.client_order_id, f"b{len(self.orders)}", OrderStatus.FILLED,
                           filled_qty=intent.qty, filled_avg_price=px)


class NoPacer:
    async def wait_for_slot(self):
        return None


def _weekdays(d):
    return d.weekday() < 5 and d != date(2027, 1, 1)


@pytest.fixture()
def lab(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ADVISORY_ONLY", False, raising=False)
    monkeypatch.setattr(settings, "PAPER_TRADING", True, raising=False)
    monkeypatch.setattr(settings, "LAB_SLEEVES_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "PAPER_LAB_START_DATE", "2027-01-04", raising=False)
    monkeypatch.setattr(settings, "PAPER_LAB_ARM_CASH", 5000.0, raising=False)
    monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", True, raising=False)
    import execution.extended_quotes as eq

    monkeypatch.setattr(eq, "paper_session_or_regular", lambda now, mo=None, label="": "regular")
    out = tmp_path / "out"
    # start_of_day_equity writes to settings.OUTPUT_DIR, one directory for every
    # xdist worker: another worker's lab cycle on another date would replace the file
    # between this cycle's write and read, and the gate would then block every BUY.
    monkeypatch.setattr(settings, "OUTPUT_DIR", out, raising=False)
    edir = le.eligibility_dir(out)
    edir.mkdir(parents=True)
    (edir / "l5_short_term_reversal.json").write_text(json.dumps({
        "group": "l5_short_term_reversal", "trades": True, "start": "2027-01-04",
        "sleeves": {"losers": LOSERS}}))
    (edir / le.EQUAL_WEIGHT_FILE).write_text(json.dumps({"sleeve_id": EW, "gate_passes": True}))
    write_target(out, LOSERS, "2026-12-31", "2027-01-04", {"AAA": 0.5, "BBB": 0.5})
    write_target(out, EW, "2026-12-31", "2027-01-04", {"AAA": 0.25, "BBB": 0.25, "CCC": 0.25, "DDD": 0.25})
    broker = FakeLabBroker({"AAA": 100.0, "BBB": 50.0, "CCC": 20.0, "DDD": 10.0})
    return {"out": out, "broker": broker}


def write_target(out, sid, signal, fill, weights):
    _, group, arm = sid.split("/")
    p = out / "lab_sleeves" / "targets" / group / arm / f"{signal}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"sleeve_id": sid, "signal_day": signal, "fill_day": fill, "weights": weights}))


def run(lab, now=NOW, **kw):
    kw.setdefault("broker", lab["broker"])
    kw.setdefault("pacer", NoPacer())
    kw.setdefault("is_trading_day", _weekdays)
    return asyncio.run(ls_mod.run_lab_sleeves(output_dir=lab["out"], now=now, **kw))


def held(broker, sid):
    return {s: round(q, 6) for (k, s), (q, _a) in broker.pos.items() if k == sid and q > 1e-9}


# ---------------------------------------------------------------------------
# End to end on a fake lab broker
# ---------------------------------------------------------------------------

def test_first_fill_day_rebalances_each_sleeve_to_its_frozen_target(lab):
    rep = run(lab)
    assert rep.ran, rep.reason
    assert held(lab["broker"], LOSERS) == {"AAA": 25.0, "BBB": 50.0}        # 2500 / 100, 2500 / 50
    assert held(lab["broker"], EW) == {"AAA": 12.5, "BBB": 25.0, "CCC": 62.5, "DDD": 125.0}
    assert {o.strategy_id for o in lab["broker"].orders} == {LOSERS, EW}
    for o in lab["broker"].orders:
        assert o.client_order_id and len(o.client_order_id) == 48
        assert o.session == "regular" and o.decision_context["provenance"] == "lab_sleeve"
    plan = json.loads(ls_mod.plan_path(lab["out"], LOSERS, FILL).read_text())
    assert plan["nav"] == pytest.approx(5000.0) and plan["target_qty"] == {"AAA": 25.0, "BBB": 50.0}


def test_retry_sends_only_the_remaining_difference_and_never_doubles(lab):
    lab["broker"].reject = {"BBB"}
    run(lab)
    assert held(lab["broker"], LOSERS) == {"AAA": 25.0}
    status = json.loads(ls_mod.status_path(lab["out"], LOSERS, FILL).read_text())
    assert not status.get("done") and status["blocks"][0]["symbol"] == "BBB"
    lab["broker"].reject = set()
    lab["broker"].quotes["AAA"] = 120.0  # prices moved: the frozen plan's quantities stand
    run(lab, now=datetime(2027, 1, 4, 16, 30, tzinfo=timezone.utc))
    assert held(lab["broker"], LOSERS) == {"AAA": 25.0, "BBB": 50.0}
    n_aaa = sum(1 for o in lab["broker"].orders if o.strategy_id == LOSERS and o.symbol == "AAA")
    assert n_aaa == 1
    run(lab, now=datetime(2027, 1, 4, 17, 30, tzinfo=timezone.utc))  # nothing left: marked done
    assert json.loads(ls_mod.status_path(lab["out"], LOSERS, FILL).read_text())["done"]
    before = len(lab["broker"].orders)
    run(lab, now=datetime(2027, 1, 4, 18, 30, tzinfo=timezone.utc))  # done: the book drifts until the next fill
    assert len(lab["broker"].orders) == before


def test_next_fill_day_resizes_kept_names_and_sells_dropped_ones(lab, monkeypatch):
    run(lab)
    run(lab, now=datetime(2027, 1, 4, 16, 30, tzinfo=timezone.utc))
    write_target(lab["out"], LOSERS, "2027-01-08", "2027-01-11", {"AAA": 0.8, "CCC": 0.2})
    monkeypatch.setattr(ss, "trading_status", lambda *a, **k: ss.TradingStatus(True, "test"))
    lab["broker"].orders.clear()
    run(lab, now=datetime(2027, 1, 11, 15, 30, tzinfo=timezone.utc))
    sides = [(o.symbol, o.side.value) for o in lab["broker"].orders if o.strategy_id == LOSERS]
    assert sides[0] == ("BBB", "sell")                 # sells first
    assert ("AAA", "buy") in sides and ("CCC", "buy") in sides
    assert held(lab["broker"], LOSERS) == {"AAA": 40.0, "CCC": 50.0}  # NAV 5000: 4000/100, 1000/20


def test_band_next_fill_day_funds_a_new_entry_with_trims_only(lab, monkeypatch):
    # Fully invested after Jan 4 (AAA 25 @100, BBB 50 @50, NAV 5000, free $0).
    # Jan 11: AAA 0.48 (trim 1 share, $100, 4% of target: in band), BBB 0.49
    # (trim 1 share, $50, 2%: in band), new entry CCC 0.02 ($100 = 5 @20).
    # Only AAA's trim is needed to fund CCC; BBB is left alone.
    run(lab)
    assert held(lab["broker"], LOSERS) == {"AAA": 25.0, "BBB": 50.0}
    write_target(lab["out"], LOSERS, "2027-01-08", "2027-01-11", {"AAA": 0.48, "BBB": 0.49, "CCC": 0.02})
    monkeypatch.setattr(ss, "trading_status", lambda *a, **k: ss.TradingStatus(True, "test"))
    lab["broker"].orders.clear()
    run(lab, now=datetime(2027, 1, 11, 15, 30, tzinfo=timezone.utc))
    sent = [(o.symbol, o.side.value, o.qty) for o in lab["broker"].orders if o.strategy_id == LOSERS]
    assert sent == [("AAA", "sell", 1.0), ("CCC", "buy", 5.0)]
    assert held(lab["broker"], LOSERS) == {"AAA": 24.0, "BBB": 50.0, "CCC": 5.0}
    # The next cycle has nothing left to send (BBB stays in band), so the plan is done.
    lab["broker"].orders.clear()
    run(lab, now=datetime(2027, 1, 11, 15, 35, tzinfo=timezone.utc))
    assert not [o for o in lab["broker"].orders if o.strategy_id == LOSERS]
    st = json.loads(ls_mod.status_path(lab["out"], LOSERS, date(2027, 1, 11)).read_text())
    assert st["done"] and not st.get("cash_skips")
    plan = ls_mod.read_plan(lab["out"], LOSERS, date(2027, 1, 11))
    assert ">=5% of target" in plan["rule"]


def test_unfillable_name_spreads_its_weight_like_the_backtest(lab):
    del lab["broker"].quotes["BBB"]
    run(lab)
    plan = json.loads(ls_mod.plan_path(lab["out"], LOSERS, FILL).read_text())
    assert plan["unfillable"] == ["BBB"] and plan["target_qty"] == {"AAA": 50.0}


L4_TREND = "lab/l4_etf_trend/trend"
L4_60_40 = "lab/l4_etf_trend/sixty_forty"


def _enable_l4(lab):
    edir = le.eligibility_dir(lab["out"])
    (edir / "l4_etf_trend.json").write_text(json.dumps({
        "group": "l4_etf_trend", "trades": True, "start": "2027-01-04",
        "sleeves": {"trend": L4_TREND, "sixty_forty": L4_60_40}}))
    write_target(lab["out"], L4_TREND, "2026-12-31", "2027-01-04", {"SPY": 0.5, "IEF": 0.3, "BIL": 0.2})
    write_target(lab["out"], L4_60_40, "2026-12-31", "2027-01-04", {"SPY": 0.6, "IEF": 0.4})
    lab["broker"].quotes.update({"SPY": 100.0, "IEF": 50.0, "BIL": 10.0})


def test_l4_never_plans_a_degraded_book_when_a_name_has_no_quote(lab):
    # Decision 5 (L4): a partial book is a different (levered) strategy, so no plan is written
    # while any target name is unquoted; the plan is write-once, so a degraded one would stick.
    _enable_l4(lab)
    del lab["broker"].quotes["BIL"]
    rep = run(lab)
    row = next(r for r in rep.sleeves if r["strategy_id"] == L4_TREND)
    assert "BIL" in row["skip"] and "next cycle" in row["skip"]
    assert not ls_mod.plan_path(lab["out"], L4_TREND, FILL).exists()
    assert held(lab["broker"], L4_TREND) == {}
    # The 60/40 arm has every name quoted and plans as before.
    assert ls_mod.plan_path(lab["out"], L4_60_40, FILL).exists()
    # The quote returns at the next cycle: the full book is planned.
    lab["broker"].quotes["BIL"] = 10.0
    run(lab, now=datetime(2027, 1, 4, 16, 30, tzinfo=timezone.utc))
    plan = json.loads(ls_mod.plan_path(lab["out"], L4_TREND, FILL).read_text())
    assert plan["unfillable"] == [] and set(plan["target_qty"]) == {"SPY", "IEF", "BIL"}


def test_l4_with_every_name_quoted_plans_as_before(lab):
    _enable_l4(lab)
    run(lab)
    plan = json.loads(ls_mod.plan_path(lab["out"], L4_TREND, FILL).read_text())
    assert plan["unfillable"] == [] and plan["target_qty"] == {"SPY": 25.0, "IEF": 30.0, "BIL": 100.0}


def test_complete_book_rule_comes_from_the_registry_and_covers_only_l4():
    from execution import lab_registry as lr

    assert lr.requires_complete_book(L4_TREND) and lr.requires_complete_book(L4_60_40)
    assert not lr.requires_complete_book(LOSERS) and not lr.requires_complete_book(EW)


def test_lack_of_cash_is_skipped_and_recorded(lab):
    lab["broker"].cash = 1000.0
    run(lab)
    st = json.loads(ls_mod.status_path(lab["out"], LOSERS, FILL).read_text())
    assert st["cash_skips"] and not st.get("done")


class SlipLabBroker(FakeLabBroker):
    """Fills buys 10 bps above the quote (price drift between the plan's quotes
    and the fill), so a fully invested basket runs a few dollars short."""

    async def submit_order(self, intent):
        orig = self.quotes[intent.symbol]
        self.quotes[intent.symbol] = orig * (1.001 if intent.side.value == "buy" else 0.999)
        try:
            return await super().submit_order(intent)
        finally:
            self.quotes[intent.symbol] = orig


@pytest.mark.parametrize("band", [0.0, ls_mod.REBALANCE_BAND_FRAC])
def test_cash_drift_buys_what_fits_then_settles(lab, monkeypatch, band):
    # Batch review #10: the last buy was all-or-nothing, so the plan never
    # finished and every later cycle re-quoted every name. With the 5% band
    # (2026-12-09) the few-dollar remainder of a kept name is in band, so the
    # plan finishes as plainly done; with no band, through the cash-limited rule.
    monkeypatch.setattr(ls_mod, "REBALANCE_BAND_FRAC", band)
    broker = SlipLabBroker(lab["broker"].quotes)
    rep = run(lab, broker=broker)
    row = next(r for r in rep.sleeves if r["strategy_id"] == LOSERS)
    bbb = next(o for o in row["orders"] if o["symbol"] == "BBB")
    assert bbb["cash_limited"] and bbb["status"] == "filled" and 0 < bbb["qty"] < 50
    run(lab, broker=broker, now=datetime(2027, 1, 4, 15, 35, tzinfo=timezone.utc))
    st = json.loads(ls_mod.status_path(lab["out"], LOSERS, FILL).read_text())
    assert st["done"]
    if band == 0.0:
        assert st["done_reason"] == "cash_limited_remainder"
    else:
        assert "done_reason" not in st
    broker.orders.clear()
    rep = run(lab, broker=broker, now=datetime(2027, 1, 4, 15, 40, tzinfo=timezone.utc))
    assert next(r for r in rep.sleeves if r["strategy_id"] == LOSERS)["skip"] == "rebalance done for this fill day"
    assert not [o for o in broker.orders if o.strategy_id == LOSERS]


def test_cash_limited_remainder_is_strict():
    buy = [("BBB", "buy", 1.0)]
    skipped = [{"status": "skipped: lack of cash"}]
    assert ls_mod._cash_limited_remainder(buy, skipped, {"BBB": 10.0}, 5000.0)       # $10 of $5000
    assert not ls_mod._cash_limited_remainder(buy, skipped, {"BBB": 30.0}, 5000.0)   # 0.6% > 0.5%
    assert not ls_mod._cash_limited_remainder([("BBB", "sell", 1.0)], skipped, {"BBB": 1.0}, 5000.0)
    assert not ls_mod._cash_limited_remainder(buy, [{"status": "deferred: step deadline"}], {"BBB": 1.0}, 5000.0)
    assert not ls_mod._cash_limited_remainder(buy, skipped, {}, 5000.0)                # no quote
    assert not ls_mod._cash_limited_remainder(buy, skipped, {"BBB": 1.0}, float("nan"))


def test_missing_target_after_the_first_fill_still_pushes(lab):
    # Batch review #10: once any target existed the alert never fired again.
    run(lab)  # Jan 4: first fill
    for d in ("2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08"):
        ss.record_evaluation(LOSERS, d, [], current=True, paused=False)
    pushes = []
    rep = run(lab, now=datetime(2027, 1, 11, 15, 30, tzinfo=timezone.utc),  # L5's next weekly fill day
              notify=lambda t, m, p: pushes.append(m))
    row = next(r for r in rep.sleeves if r["strategy_id"] == LOSERS)
    assert row["targets_missing"] == "2027-01-11"
    assert any(LOSERS in m and "2027-01-11" in m for m in pushes)


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("patch, reason", [
    ({"LAB_SLEEVES_ENABLED": False}, "LAB_SLEEVES_ENABLED is off"),
    ({"ADVISORY_ONLY": True}, "ADVISORY_ONLY"),
    ({"PAPER_TRADING": False}, "going live"),
])
def test_gates_place_nothing(lab, monkeypatch, patch, reason):
    for k, v in patch.items():
        monkeypatch.setattr(settings, k, v, raising=False)
    rep = run(lab)
    assert reason in (rep.reason or "") and lab["broker"].orders == []


def test_nothing_before_the_start(lab):
    rep = run(lab, now=datetime(2026, 12, 31, 15, 30, tzinfo=timezone.utc))
    assert "before the lab's start" in rep.reason and lab["broker"].orders == []


@pytest.mark.parametrize("session", ["pre", "post", None])
def test_regular_hours_only(lab, monkeypatch, session):
    import execution.extended_quotes as eq

    monkeypatch.setattr(eq, "paper_session_or_regular", lambda *a, **k: session)
    rep = run(lab)
    assert "regular hours only" in rep.reason and lab["broker"].orders == []


def test_abandoned_cycle_writes_and_orders_nothing(lab):
    rep = run(lab, may_persist=lambda: False)
    assert lab["broker"].orders == []
    assert not ls_mod.plan_path(lab["out"], LOSERS, FILL).exists()
    assert not (lab["out"] / "lab_sleeves" / ls_mod.STATUS_FILE).exists()
    assert rep.sleeves


def test_cycle_abandoned_mid_run_stops_ordering(lab):
    calls = {"n": 0}

    def flip():
        calls["n"] += 1
        return calls["n"] < 4

    run(lab, may_persist=flip)
    assert len(lab["broker"].orders) < 6


def test_a_paused_sleeve_holds_and_its_control_trades(lab):
    ss.insert_pause(LOSERS, ss.StopResult("drawdown", True, True, -0.3, -0.25), session_date="2027-01-04",
                    evidence={})
    run(lab)
    assert held(lab["broker"], LOSERS) == {} and held(lab["broker"], EW)


def test_stops_not_current_after_the_first_fill_blocks(lab):
    run(lab)  # Jan 4: nothing to evaluate before the first fill
    write_target(lab["out"], LOSERS, "2027-01-08", "2027-01-11", {"AAA": 1.0})
    lab["broker"].orders.clear()
    rep = run(lab, now=datetime(2027, 1, 11, 15, 30, tzinfo=timezone.utc))
    row = next(r for r in rep.sleeves if r["strategy_id"] == LOSERS)
    assert "not evaluated" in row["skip"] and lab["broker"].orders == []


def test_after_an_unpause_it_resumes_at_the_next_rebalance(lab, monkeypatch):
    run(lab)
    run(lab, now=datetime(2027, 1, 4, 16, 30, tzinfo=timezone.utc))
    ss.insert_pause(LOSERS, ss.StopResult("drawdown", True, True, -0.3, -0.25), session_date="2027-01-05",
                    evidence={})
    ss.unpause(LOSERS, actor="op", reason="ok", now=datetime(2027, 1, 7, 15, tzinfo=timezone.utc))
    for d in ("2027-01-06", "2027-01-07", "2027-01-08", "2027-01-11"):
        ss.record_evaluation(LOSERS, d, [], current=True, paused=False)
    # A target signalled before the un-pause (Jan 6): not traded.
    write_target(lab["out"], LOSERS, "2027-01-06", "2027-01-07", {"AAA": 1.0})
    lab["broker"].orders.clear()
    rep = run(lab, now=datetime(2027, 1, 7, 16, tzinfo=timezone.utc))
    assert "resumes at its next scheduled rebalance" in next(
        r for r in rep.sleeves if r["strategy_id"] == LOSERS)["skip"]
    # The next one (signalled Jan 8): traded.
    write_target(lab["out"], LOSERS, "2027-01-08", "2027-01-11", {"AAA": 1.0})
    run(lab, now=datetime(2027, 1, 11, 15, 30, tzinfo=timezone.utc))
    assert set(held(lab["broker"], LOSERS)) == {"AAA"}


def test_missing_target_on_a_fill_day_pushes_once(lab):
    for p in (lab["out"] / "lab_sleeves" / "targets").rglob("*.json"):
        p.unlink()
    pushes = []
    run(lab, notify=lambda t, m, p: pushes.append((t, p)))
    run(lab, now=datetime(2027, 1, 4, 16, 30, tzinfo=timezone.utc), notify=lambda t, m, p: pushes.append((t, p)))
    assert pushes and len(pushes) == 2  # one per sleeve, once
    assert all(p == "high" for _t, p in pushes)


def test_a_malformed_target_is_never_traded(lab):
    _, group, arm = LOSERS.split("/")
    p = lab["out"] / "lab_sleeves" / "targets" / group / arm / "2026-12-31.json"
    p.write_text(json.dumps({"sleeve_id": LOSERS, "signal_day": "2026-12-31", "fill_day": "2027-01-04",
                             "weights": {"AAA": 0.9, "BBB": 0.9}}))
    run(lab)
    assert held(lab["broker"], LOSERS) == {}


def test_refuses_a_broker_not_on_the_lab_ledger(lab):
    lab["broker"].store.ledger = "main"
    rep = run(lab)
    assert "not on the lab ledger" in rep.reason and lab["broker"].orders == []


def test_the_lab_order_rate_is_its_own(lab, monkeypatch):
    seen = {}
    import execution.risk_gate as rg

    real = rg.PreTradeRiskGate

    def spy(**kw):
        seen.update(kw)
        return real(**kw)

    monkeypatch.setattr(rg, "PreTradeRiskGate", spy)
    monkeypatch.setattr(settings, "PAPER_LAB_MAX_ORDER_RATE_PER_MIN", 60, raising=False)
    run(lab)
    assert seen["max_order_rate_per_min"] == 60
    assert settings.MAX_ORDER_RATE_PER_MIN == 10  # the main account's limit is untouched


def test_preview_writes_orders_and_pushes_nothing(lab):
    rep = run(lab, now=datetime(2027, 1, 2, 15, tzinfo=timezone.utc), preview=True)
    assert rep.ran and lab["broker"].orders == []
    assert not (lab["out"] / "lab_sleeves" / "plans").exists()
    row = next(r for r in rep.sleeves if r["strategy_id"] == LOSERS)
    assert {(o["symbol"], o["side"]) for o in row["orders"]} == {("AAA", "buy"), ("BBB", "buy")}


# ---------------------------------------------------------------------------
# Settings, wiring, isolation
# ---------------------------------------------------------------------------

def test_settings_ship_on_and_at_60():
    from settings import Settings

    f = Settings.model_fields
    assert f["LAB_SLEEVES_ENABLED"].default is True
    assert f["PAPER_LAB_MAX_ORDER_RATE_PER_MIN"].default == 60
    assert f["MAX_ORDER_RATE_PER_MIN"].default == 10
    from shared.env_io import ALLOWED_KEYS
    from settings_keysets import DANGEROUS_KEYS

    assert {"LAB_SLEEVES_ENABLED", "PAPER_LAB_MAX_ORDER_RATE_PER_MIN"} <= set(ALLOWED_KEYS)
    assert not {"LAB_SLEEVES_ENABLED", "PAPER_LAB_MAX_ORDER_RATE_PER_MIN"} & set(DANGEROUS_KEYS)


def test_the_step_runs_after_the_rule_arm_sleeves_and_before_the_snapshot():
    src = (REPO / "main_orchestrator.py").read_text()
    block = src[src.index("RuleArmSleeveStep(),"):src.index("StateSnapshotStep(),")]
    assert "LabSleeveStep()" in block


def test_step_skips_synthetic_and_dry_run_cycles(monkeypatch):
    from pipeline import production_steps as ps

    called = []

    async def fake(**kw):
        called.append(kw)
        return SimpleNamespace(ran=True, reason=None, deferred=0, sleeves=[])

    monkeypatch.setattr(ls_mod, "run_lab_sleeves", fake)
    ctx = SimpleNamespace(force_account=True, context_extras={}, macro_dto=None)
    monkeypatch.setattr(ps, "should_persist", lambda c: True)
    asyncio.run(ps.LabSleeveStep().run(ctx))
    ctx.force_account = False
    monkeypatch.setattr(ps, "should_persist", lambda c: False)
    asyncio.run(ps.LabSleeveStep().run(ctx))
    assert called == []
    monkeypatch.setattr(ps, "should_persist", lambda c: True)
    asyncio.run(ps.LabSleeveStep().run(ctx))
    assert len(called) == 1 and ctx.context_extras["lab_sleeves"]["ran"] is True
    assert called[0]["may_persist"]() is True


def test_isolation_guard_it_only_reaches_the_lab_ledger():
    """AST guard: the runner opens no store or broker but the lab ledger's,
    and imports nothing that writes the main account, transactions_store,
    Kelly, the feature-freeze count or main_pipeline's risk context."""
    tree = ast.parse(Path(ls_mod.__file__).read_text())
    calls = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", None)
             for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not calls & {"PaperAccountStore", "FMPPaperBroker"}
    assert "open_lab_broker" in calls
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    mods |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    banned = {"transactions_store", "data.paper_account_store", "sizing.kelly", "execution.fmp_paper_broker",
              "scripts.feature_freeze_status", "main_orchestrator", "execution.model_trade_policy"}
    assert not mods & banned


def test_real_lab_store_refuses_and_main_store_is_untouched(lab):
    """With the real lab ledger: the lab store's guard means a lab id can never
    land on the main account, and nothing here writes the main DB."""
    from data.paper_account_store import PaperAccountStore
    from execution import paper_lab_ledger

    broker = paper_lab_ledger.open_lab_broker()
    assert broker is not None and broker.store.ledger == "lab"
    main = PaperAccountStore()
    try:
        before = (main.count_closed_trades("main_pipeline"), main.open_position_symbols(LOSERS))
        assert main._ledger_refusal(LOSERS)  # the main store refuses every lab/ id
    finally:
        main.release()
    run(lab)  # the fake broker trades; the main DB is not touched
    main = PaperAccountStore()
    try:
        assert (main.count_closed_trades("main_pipeline"), main.open_position_symbols(LOSERS)) == before
    finally:
        main.release()


def test_cadence_matches_the_builder():
    from scripts import lab_sleeve_build as sb

    assert ls_mod.CADENCE == {sid: spec.cadence for sid, spec in sb.ARMS.items()}


def test_plan_targets_and_remaining_orders_pure():
    q, unf = ls_mod.plan_targets({"A": 0.5, "B": 0.5}, {"A": 10.0}, 1000.0)
    assert q == {"A": 100.0} and unf == ["B"]
    orders = ls_mod.remaining_orders({"A": 10.0, "C": 1.0}, {"A": 4.0, "B": 2.0}, {"A": 1.0, "B": 1.0, "C": 1.0})
    assert orders == [("B", "sell", 2.0), ("A", "buy", 6.0), ("C", "buy", 1.0)]
    assert ls_mod.remaining_orders({"A": 10.0000001}, {"A": 10.0}, {"A": 1.0}) == []


# ---------------------------------------------------------------------------
# Exits sell exactly what is held (CMCSA dust, L5, 2026-12-14)
# ---------------------------------------------------------------------------

def test_exit_sells_the_exact_held_quantity_not_a_truncated_one():
    """A held 4.0217159999 used to go out as ``_qty`` -> 4.021715, leaving
    ~1e-6 of dust that no later cycle sold (both tolerances skip it)."""
    held_q = 4.0217159999
    assert ls_mod._qty(held_q) == 4.021715  # the truncation that left the dust
    assert ls_mod.remaining_orders({}, {"CMCSA": held_q}, {"CMCSA": 26.76}) == [("CMCSA", "sell", held_q)]


def test_exit_sells_dust_already_held():
    """The dust the old rule left (9.99999999e-07, worth ~$0.00003) is under
    both QTY_TOL and NOTIONAL_TOL, yet a name leaving the book is sold whole."""
    dust = 9.9999999925159955e-07
    assert ls_mod.remaining_orders({"AAA": 1.0}, {"AAA": 1.0, "CMCSA": dust},
                                   {"AAA": 10.0, "CMCSA": 26.76}) == [("CMCSA", "sell", dust)]
    # Under the paper store's own epsilon a quantity is no position: nothing to send.
    assert ls_mod.remaining_orders({}, {"CMCSA": 5e-10}, {"CMCSA": 26.76}) == []


def test_exit_without_a_price_still_sells_the_exact_quantity():
    # The order loop skips it ("no live quote") until a quote arrives; the plan keeps it.
    assert ls_mod.remaining_orders({}, {"X": 2.5000004}, {}) == [("X", "sell", 2.5000004)]


def test_entry_and_partial_rebalance_still_truncate():
    # Only exits change: a buy and an out-of-band trim keep the 1e-6 truncation.
    assert ls_mod.remaining_orders({"A": 10.12345678}, {}, {"A": 1.0}) == [("A", "buy", 10.123456)]
    assert ls_mod.remaining_orders({"A": 5.0}, {"A": 10.12345678}, {"A": 1.0}) == [("A", "sell", 5.123456)]


def test_end_to_end_exit_leaves_no_dust_and_clears_old_dust(lab):
    """Through the runner and the fake broker: a name outside the target held
    at a float that truncation would shave, and an old 1e-6 dust holding, are
    both sold to exactly zero on the fill day."""
    b = lab["broker"]
    b.quotes.update({"CCC": 20.0, "DDD": 10.0})
    b.pos[(LOSERS, "CCC")] = [4.0217159999, 20.0]
    b.pos[(LOSERS, "DDD")] = [9.9999999925159955e-07, 10.0]
    b.cash -= 4.0217159999 * 20.0
    rep = run(lab)
    assert rep.ran, rep.reason
    sells = {o.symbol: o.qty for o in b.orders if o.strategy_id == LOSERS and o.side.value == "sell"}
    assert sells == {"CCC": 4.0217159999, "DDD": 9.9999999925159955e-07}
    assert b.pos[(LOSERS, "CCC")][0] == 0.0 and b.pos[(LOSERS, "DDD")][0] == 0.0
    assert set(held(b, LOSERS)) == {"AAA", "BBB"}


# ---------------------------------------------------------------------------
# Rebalance band (operator decision of 2026-12-09): kept names trade only when
# off target by >= REBALANCE_BAND_FRAC of the target; trims fund entries.
# ---------------------------------------------------------------------------

def test_band_skips_in_band_kept_names_both_ways():
    ro = ls_mod.remaining_orders
    assert ls_mod.REBALANCE_BAND_FRAC == 0.05
    # 4% over and 4% under target, plenty of free cash: nothing to do.
    assert ro({"A": 100.0, "B": 100.0}, {"A": 104.0, "B": 96.0}, {"A": 1.0, "B": 1.0}, free_cash=1e6) == []


def test_band_edge_at_exactly_five_percent_trades():
    ro = ls_mod.remaining_orders
    assert ro({"A": 100.0}, {"A": 95.0}, {"A": 1.0}, free_cash=1e6) == [("A", "buy", 5.0)]
    assert ro({"A": 100.0}, {"A": 105.0}, {"A": 1.0}, free_cash=1e6) == [("A", "sell", 5.0)]


def test_band_never_blocks_entries_or_exits_even_tiny():
    ro = ls_mod.remaining_orders
    orders = ro({"NEW": 0.5}, {"OLD": 0.5}, {"NEW": 1.0, "OLD": 1.0}, free_cash=1e6)
    assert orders == [("OLD", "sell", 0.5), ("NEW", "buy", 0.5)]


def test_band_adds_trims_largest_first_only_until_entries_are_funded():
    ro = ls_mod.remaining_orders
    target = {"A": 96.0, "B": 98.0, "C": 99.0, "N": 3.0}     # A trim $4, B $2, C $1; entry N $3 at $1
    held = {"A": 100.0, "B": 100.0, "C": 100.0}
    px = {"A": 1.0, "B": 1.0, "C": 1.0, "N": 1.0}
    assert ro(target, held, px, free_cash=0.0) == [("A", "sell", 4.0), ("N", "buy", 3.0)]
    # A shortfall of $5 needs A then B (sells listed by symbol).
    target["N"] = 5.0
    assert ro(target, held, px, free_cash=0.0) == [("A", "sell", 4.0), ("B", "sell", 2.0), ("N", "buy", 5.0)]
    # Enough free cash: no trims at all.
    assert ro(target, held, px, free_cash=5.0) == [("N", "buy", 5.0)]
    # Must-trade sells count toward funding: an exit of $5 pays for the entry.
    assert ro({**target, "X": 0.0}, {**held, "X": 5.0}, {**px, "X": 1.0}, free_cash=0.0) == [
        ("X", "sell", 5.0), ("N", "buy", 5.0)]


@pytest.mark.parametrize("free", [-0.03, -1e-9, 0.0, None])
def test_band_adds_no_trim_when_there_are_no_entries(free):
    """Batch review 28 br004: with nothing to buy, an overdraft of a few cents
    (a fill above the prelude quote, float noise) must not sell an in-band name:
    trims are added only to fund entries."""
    ro = ls_mod.remaining_orders
    target = {"A": 98.0, "B": 100.0}
    held = {"A": 100.0, "B": 100.0}
    assert ro(target, held, {"A": 1.0, "B": 1.0}, free_cash=free) == []


def test_band_negative_free_cash_still_counts_when_there_are_entries():
    ro = ls_mod.remaining_orders
    target = {"A": 96.0, "B": 98.0, "N": 3.0}      # trims A $4, B $2; entry N $3
    held = {"A": 100.0, "B": 100.0}
    px = {"A": 1.0, "B": 1.0, "N": 1.0}
    # An overdraft of $2 raises the shortfall to $5: A then B are both needed.
    assert ro(target, held, px, free_cash=-2.0) == [("A", "sell", 4.0), ("B", "sell", 2.0), ("N", "buy", 3.0)]
    # A shortfall of a cent or less is covered: no trim for float noise.
    assert ro(target, held, px, free_cash=3.0 - 0.005) == [("N", "buy", 3.0)]


def test_band_a_one_cent_entry_is_still_funded():
    """Review of #1701: the gate is "any must-trade buy", so an entry worth
    exactly NOTIONAL_TOL (the smallest buy the filter keeps) is never starved."""
    ro = ls_mod.remaining_orders
    orders = ro({"A": 98.0, "N": 0.01}, {"A": 100.0}, {"A": 1.0, "N": 1.0}, free_cash=-2.0)
    assert orders == [("A", "sell", 2.0), ("N", "buy", 0.01)]


@pytest.mark.parametrize("free", [None, float("nan"), float("inf")])
def test_band_unknown_free_cash_counts_as_zero(free):
    ro = ls_mod.remaining_orders
    orders = ro({"A": 98.0, "N": 2.0}, {"A": 100.0}, {"A": 1.0, "N": 1.0}, free_cash=free)
    assert orders == [("A", "sell", 2.0), ("N", "buy", 2.0)]


def test_band_never_adds_an_in_band_top_up_buy():
    ro = ls_mod.remaining_orders
    # Lots of cash and an under-target kept name: still no top-up.
    assert ro({"A": 100.0, "B": 100.0}, {"A": 97.0, "B": 104.0}, {"A": 1.0, "B": 1.0}, free_cash=1e6) == []


def test_band_does_not_skip_a_name_with_no_price():
    ro = ls_mod.remaining_orders
    assert ro({"A": 100.0}, {"A": 99.0}, {}, free_cash=1e6) == [("A", "buy", 1.0)]
    assert ro({"A": 100.0}, {"A": 99.0}, {"A": float("nan")}, free_cash=1e6) == [("A", "buy", 1.0)]


def test_band_removes_dust_across_a_drifted_book():
    ro = ls_mod.remaining_orders
    names = [f"S{i:02d}" for i in range(20)]
    target = {s: 100.0 for s in names}
    held = {s: 100.0 * (1 + (0.009 if i % 2 else -0.009)) for i, s in enumerate(names)}
    assert ro(target, held, {s: 10.0 for s in names}, free_cash=0.0) == []
    assert len(ro(target, held, {s: 10.0 for s in names}, free_cash=0.0, band_frac=0.0)) == 20


# Opus API audit f0643 (2026-11-30): the abandon / deadline gate is re-checked
# after the rate-limit wait, right before submission (it used to run only
# before the wait, which can take up to a minute).
class _AbandoningPacer:
    def __init__(self, state):
        self.state = state

    async def wait_for_slot(self):
        self.state["live"] = False


class _ClockJumpPacer:
    def __init__(self, clk):
        self.clk = clk

    async def wait_for_slot(self):
        self.clk["t"] += 1000.0


def test_cycle_abandoned_during_rate_wait_places_nothing(lab):
    state = {"live": True}
    rep = run(lab, pacer=_AbandoningPacer(state), may_persist=lambda: state["live"])
    assert lab["broker"].orders == []
    statuses = {o["status"] for s in rep.sleeves for o in s.get("orders", [])}
    assert statuses == {"skipped: cycle abandoned"}


def test_deadline_passed_during_rate_wait_defers_the_order(lab):
    clk = {"t": 0.0}
    rep = run(lab, pacer=_ClockJumpPacer(clk), clock=lambda: clk["t"], deadline_s=500.0)
    assert lab["broker"].orders == []
    statuses = {o["status"] for s in rep.sleeves for o in s.get("orders", [])}
    assert statuses == {"deferred: step deadline"}
    assert rep.deferred >= 1


# ---------------------------------------------------------------------------
# The quote prelude honors the step deadline (2026-12-03, docs/known_issues/
# lab_sleeve_fill_day_duration_2026_12.md "Open risk")
# ---------------------------------------------------------------------------
def _tick_quotes(lab, clk, step):
    """Each live-quote fetch advances the fake clock by ``step``; returns the fetch log."""
    broker = lab["broker"]
    calls = []
    orig = broker.get_live_quote_price

    async def slow(sym):
        calls.append(sym)
        clk["t"] += step
        return await orig(sym)

    broker.get_live_quote_price = slow
    return calls


def _plan_files(out):
    d = out / "lab_sleeves" / "plans"
    return sorted(f for f in d.rglob("*.json") if not f.name.endswith(".status.json")) if d.exists() else []


def test_prelude_stops_at_the_deadline_and_never_plans_or_orders_on_missing_quotes(lab, caplog):
    clk = {"t": 0.0}
    calls = _tick_quotes(lab, clk, 100.0)
    with caplog.at_level("WARNING", logger=ls_mod.logger.name):
        rep = run(lab, clock=lambda: clk["t"], deadline_s=150.0)
    # AAA (t 0 -> 100), BBB (100 -> 200), then 200 > 150: CCC and DDD are never fetched.
    assert calls == ["AAA", "BBB"]
    assert lab["broker"].orders == []                      # nothing placed
    rows = {r["strategy_id"]: r for r in rep.sleeves}
    # LOSERS needs AAA, BBB only: planned, every order deferred by the existing rule.
    assert {o["status"] for o in rows[LOSERS]["orders"]} == {"deferred: step deadline"}
    assert len(rows[LOSERS]["orders"]) == 2
    # EW also needs CCC, DDD (never quoted): no plan, no orders, a skip reason, never a stale price.
    assert "quote prelude" in rows[EW]["skip"]
    assert "2 target/held name(s) have no quote" in rows[EW]["skip"]
    assert "orders" not in rows[EW]
    assert not any("equal_weight" in str(f) for f in _plan_files(lab["out"]))
    assert rep.deferred == 2 and rep.ran
    warns = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "quote prelude" in r.getMessage()]
    assert len(warns) == 1
    assert "2 of 4 quotes fetched" in warns[0] and "2 orders deferred" in warns[0] and "1 sleeves not planned" in warns[0]


def test_prelude_cut_on_a_retry_defers_the_planned_orders_and_the_next_cycle_finishes(lab):
    # Cycle 1 with ample time plans both sleeves but the rate wait defers every order.
    clk = {"t": 0.0}
    run(lab, pacer=_ClockJumpPacer(clk), clock=lambda: clk["t"], deadline_s=500.0)
    assert lab["broker"].orders == []
    assert len(_plan_files(lab["out"])) == 2
    # Cycle 2: the prelude is cut after its first quote; plans exist, so orders come from them and defer.
    clk2 = {"t": 0.0}
    calls = _tick_quotes(lab, clk2, 100.0)
    rep = run(lab, clock=lambda: clk2["t"], deadline_s=50.0)
    assert calls == ["AAA"]
    assert lab["broker"].orders == []
    statuses = {o["status"] for s in rep.sleeves for o in s.get("orders", [])}
    assert statuses == {"deferred: step deadline"}
    # Cycle 3 (fresh budget) completes the books exactly as a first run would.
    lab["broker"].get_live_quote_price = type(lab["broker"]).get_live_quote_price.__get__(lab["broker"])
    run(lab)
    assert held(lab["broker"], LOSERS) == {"AAA": 25.0, "BBB": 50.0}
    assert held(lab["broker"], EW) == {"AAA": 12.5, "BBB": 25.0, "CCC": 62.5, "DDD": 125.0}


def test_prelude_cut_cycle_never_marks_a_planned_sleeve_done_and_a_later_cycle_does(lab):
    """Regression pin (batch review 19, br005): a deadline-cut cycle defers every order, so the
    sleeve's status file must not be done; it counts the attempt and the next ample cycle finishes."""
    fill = FILL
    # Cycle 1 (ample time, rate wait defers every order) writes the plans and leaves orders open.
    clk = {"t": 0.0}
    run(lab, pacer=_ClockJumpPacer(clk), clock=lambda: clk["t"], deadline_s=500.0)
    assert len(_plan_files(lab["out"])) == 2
    before = {sid: ls_mod.read_status(lab["out"], sid, fill) for sid in (LOSERS, EW)}
    assert all(not st.get("done") for st in before.values())
    # Cycle 2: cut mid-prelude; plans exist so each sleeve runs from its plan and defers.
    clk2 = {"t": 0.0}
    _tick_quotes(lab, clk2, 100.0)
    rep = run(lab, clock=lambda: clk2["t"], deadline_s=50.0)
    assert rep.deferred >= 1 and lab["broker"].orders == []
    for sid in (LOSERS, EW):
        st = ls_mod.read_status(lab["out"], sid, fill)
        assert ls_mod.status_path(lab["out"], sid, fill).exists()
        assert not st.get("done") and "done_at" not in st
        assert st["attempts"] == before[sid]["attempts"] + 1
    # Cycle 3 (fresh budget, real quotes) sends the orders; done is set only by a cycle that finds
    # nothing left to send, so cycle 4 marks both sleeves done.
    lab["broker"].get_live_quote_price = type(lab["broker"]).get_live_quote_price.__get__(lab["broker"])
    run(lab)
    assert held(lab["broker"], LOSERS) == {"AAA": 25.0, "BBB": 50.0}
    for sid in (LOSERS, EW):
        assert not ls_mod.read_status(lab["out"], sid, fill).get("done")
    run(lab)
    for sid in (LOSERS, EW):
        assert ls_mod.read_status(lab["out"], sid, fill).get("done") is True


def test_ample_budget_prelude_behaves_exactly_as_before(lab, tmp_path):
    clk = {"t": 0.0}
    calls = _tick_quotes(lab, clk, 1.0)
    rep = run(lab, clock=lambda: clk["t"], deadline_s=1440.0)
    assert calls == ["AAA", "BBB", "CCC", "DDD"]
    assert rep.deferred == 0
    assert held(lab["broker"], LOSERS) == {"AAA": 25.0, "BBB": 50.0}
    assert held(lab["broker"], EW) == {"AAA": 12.5, "BBB": 25.0, "CCC": 62.5, "DDD": 125.0}
    assert len(_plan_files(lab["out"])) == 2


def test_preview_prelude_ignores_the_step_deadline(lab):
    clk = {"t": 0.0}
    calls = _tick_quotes(lab, clk, 100.0)
    rep = run(lab, clock=lambda: clk["t"], deadline_s=50.0, preview=True)
    assert calls == ["AAA", "BBB", "CCC", "DDD"]
    assert lab["broker"].orders == [] and rep.ran


# ---------------------------------------------------------------------------
# Unpriced marks on the lab ledger (execution/unpriced_marks.py, 2026-11-30)
# ---------------------------------------------------------------------------

class UnpricedLabBroker(FakeLabBroker):
    """A lab book where ``ZZZ`` (another arm's holding) has no live quote: the
    store values it at cost and flags it, account and position alike."""

    def __init__(self, quotes, zzz_value):
        super().__init__(quotes)
        self.pos[("lab/control/other", "ZZZ")] = [zzz_value / 10.0, 10.0]
        self.cash -= zzz_value

    async def get_open_positions(self):
        import dataclasses

        return [dataclasses.replace(p, mark_is_estimated=True) if p.symbol == "ZZZ" else p
                for p in await super().get_open_positions()]

    async def get_account(self):
        import dataclasses

        acct = await super().get_account()
        q, avg = self.pos[("lab/control/other", "ZZZ")]
        return dataclasses.replace(acct, mark_is_estimated=True, unpriced_value=q * avg,
                                   unpriced_symbols=("ZZZ",))


def _lab_sod(lab):
    from execution import start_of_day_equity as sod

    path = Path(settings.OUTPUT_DIR) / sod.LEDGER_FILENAMES["lab"]
    return json.loads(path.read_text()) if path.exists() else None


def test_lab_records_start_of_day_and_buys_with_a_small_unpriced_holding(lab, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", lab["out"], raising=False)
    broker = UnpricedLabBroker(lab["broker"].quotes, zzz_value=200.0)  # 0.2% of $100,000
    rep = run(lab, broker=broker)
    assert rep.ran
    doc = _lab_sod(lab)
    assert doc is not None and doc["equity"] == pytest.approx(100_000.0)
    assert doc["unpriced_symbols"] == ["ZZZ"]
    assert held(broker, LOSERS)  # the BUYs went through


def test_lab_over_the_limit_records_nothing_and_blocks_buys(lab, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", lab["out"], raising=False)
    broker = UnpricedLabBroker(lab["broker"].quotes, zzz_value=2_000.0)  # 2% > 0.5%
    rep = run(lab, broker=broker)
    assert rep.ran
    assert _lab_sod(lab) is None
    assert held(broker, LOSERS) == {}
    assert all(i.side.value != "buy" for i in broker.orders)


def test_lab_preview_with_an_unpriced_holding_writes_no_start_of_day(lab, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", lab["out"], raising=False)
    broker = UnpricedLabBroker(lab["broker"].quotes, zzz_value=200.0)
    rep = run(lab, now=datetime(2027, 1, 2, 15, tzinfo=timezone.utc), broker=broker, preview=True)
    assert rep.ran and broker.orders == []
    assert _lab_sod(lab) is None


# ---------------------------------------------------------------------------
# sw111: missing macro data keeps the macro kill switch on for lab orders
# ---------------------------------------------------------------------------

def _unavailable_macro():
    from dto_models import MacroEconomicDTO

    nan = float("nan")
    return MacroEconomicDTO(yield_curve_10y_2y=nan, high_yield_oas=nan, inflation_rate=nan,
                            vix_value=nan, sahm_rule_indicator=nan, data_unavailable=True)


def test_missing_macro_data_keeps_the_macro_check_and_blocks_lab_buys(lab, monkeypatch):
    """The regime-veto skip used to drop macro_kill_switch even when the macro
    data was missing, so lab BUYs went through a missing-data fail-closed
    that main_pipeline and the rule-arm sleeves keep."""
    monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True, raising=False)
    run(lab, macro_dto=_unavailable_macro())
    assert held(lab["broker"], LOSERS) == {}
    assert held(lab["broker"], EW) == {}


def test_measured_macro_still_skips_the_regime_veto_for_lab_buys(lab, monkeypatch):
    from dto_models import MacroEconomicDTO

    monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True, raising=False)
    # Measured and in a kill-switch state (VIX 40): the paper regime skip
    # still lets the lab trade, exactly as before.
    stressed = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0,
                                vix_value=40.0, sahm_rule_indicator=0.0)
    assert stressed.killSwitch and not stressed.data_unavailable
    run(lab, macro_dto=stressed)
    assert held(lab["broker"], LOSERS) == {"AAA": 25.0, "BBB": 50.0}


# lr036 (review 2026-11-30): a partly invested target (L1's managed arm below
# full exposure) keeps the rest in cash, in the plan and end to end.

def test_plan_targets_keeps_a_partly_invested_targets_cash():
    q, unf = ls_mod.plan_targets({"A": 0.3, "B": 0.3}, {"A": 10.0, "B": 20.0}, 1000.0)
    assert q == {"A": 30.0, "B": 15.0} and unf == []
    assert 30.0 * 10.0 + 15.0 * 20.0 == pytest.approx(600.0)   # 60% invested, 40% cash
    # A name with no quote spreads its weight over the rest; the total stays 60%.
    q, unf = ls_mod.plan_targets({"A": 0.3, "B": 0.3}, {"A": 10.0}, 1000.0)
    assert q == {"A": 60.0} and unf == ["B"]


def test_a_partly_invested_target_keeps_its_cash_end_to_end(lab):
    write_target(lab["out"], LOSERS, "2026-12-31", "2027-01-04", {"AAA": 0.3, "BBB": 0.3})
    cash0 = lab["broker"].cash
    rep = run(lab)
    assert rep.ran, rep.reason
    assert held(lab["broker"], LOSERS) == {"AAA": 15.0, "BBB": 30.0}       # 1500 / 100, 1500 / 50
    spent_on_losers = sum(o.qty * lab["broker"].quotes[o.symbol] for o in lab["broker"].orders
                          if o.strategy_id == LOSERS)
    assert spent_on_losers == pytest.approx(3000.0)                       # 60% of 5,000; 2,000 stays cash
    plan = json.loads(ls_mod.plan_path(lab["out"], LOSERS, FILL).read_text())
    assert plan["invested"] == pytest.approx(0.6) and plan["nav"] == pytest.approx(5000.0)
    assert lab["broker"].cash == pytest.approx(cash0 - 3000.0 - 5000.0)  # EW is fully invested


# ---------------------------------------------------------------------------
# The lab book is marked only when a sleeve has work (2026-12-03, ~430 quotes per idle cycle)
# ---------------------------------------------------------------------------

class _CountingMarks:
    """Counts the direct position/account reads a marking store would price live."""

    def __init__(self, broker):
        self.n = []
        for name in ("get_open_positions", "get_account"):
            orig = getattr(broker, name)

            async def wrapped(_orig=orig, _name=name):
                self.n.append(_name)
                return await _orig()
            setattr(broker, name, wrapped)


def test_every_sleeve_skipped_marks_nothing_and_quotes_nothing(lab):
    run(lab)  # Jan 4: both sleeves rebalance
    run(lab)  # the next cycle finds nothing left to send and marks each sleeve done
    b = lab["broker"]
    b.mark_calls.clear()
    b.quote_calls.clear()
    direct = _CountingMarks(b)
    n_orders = len(b.orders)
    rep = run(lab)  # same fill day again: "rebalance done" for every sleeve
    assert rep.ran and "positions not marked" in rep.reason
    assert all(r.get("skip") == "rebalance done for this fill day" for r in rep.sleeves) and len(rep.sleeves) == 2
    assert b.mark_calls == [] and direct.n == [] and b.quote_calls == []
    assert len(b.orders) == n_orders
    status = json.loads((ls_mod.sleeves_dir(lab["out"]) / ls_mod.STATUS_FILE).read_text())
    assert status["ran"] is True and "positions not marked" in status["reason"]


def test_no_targets_marks_nothing_and_keeps_the_targets_missing_push(lab):
    run(lab)
    run(lab)  # both sleeves done for the Jan 4 fill day
    for d in ("2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08"):
        ss.record_evaluation(LOSERS, d, [], current=True, paused=False)
    b = lab["broker"]
    b.mark_calls.clear()
    direct = _CountingMarks(b)
    pushes = []
    rep = run(lab, now=datetime(2027, 1, 11, 15, 30, tzinfo=timezone.utc), notify=lambda t, m, p: pushes.append(m))
    assert rep.ran and "positions not marked" in rep.reason
    assert b.mark_calls == [] and direct.n == []
    assert any(LOSERS in m and "2027-01-11" in m for m in pushes)


def test_a_sleeve_that_is_not_trading_ok_marks_nothing(lab):
    # A target that carries no signal day is never traded; with no other sleeve with work, no mark.
    p = next((lab["out"] / "lab_sleeves" / "targets").rglob("2026-12-31.json"))
    for f in (lab["out"] / "lab_sleeves" / "targets").rglob("2026-12-31.json"):
        d = json.loads(f.read_text())
        d["signal_day"] = "not-a-date"
        f.write_text(json.dumps(d))
    b = lab["broker"]
    direct = _CountingMarks(b)
    rep = run(lab)
    assert p and rep.ran and "positions not marked" in rep.reason
    assert b.mark_calls == [] and direct.n == [] and b.quote_calls == [] and b.orders == []


def test_a_cycle_with_work_marks_the_book_exactly_once(lab):
    b = lab["broker"]
    direct = _CountingMarks(b)
    rep = run(lab)
    assert rep.ran, rep.reason
    assert b.mark_calls == ["both"]
    # the single mark is the only one: the fake's own reads ran once, inside it
    assert direct.n == ["get_account", "get_open_positions"]
    assert held(b, LOSERS) == {"AAA": 25.0, "BBB": 50.0}
    assert held(b, EW) == {"AAA": 12.5, "BBB": 25.0, "CCC": 62.5, "DDD": 125.0}
    assert len(b.orders) == 6


def test_a_broker_without_the_combined_read_still_works(lab):
    b = lab["broker"]
    b.get_account_and_positions = None
    rep = run(lab)
    assert rep.ran and len(b.orders) == 6


# ---------------------------------------------------------------------------
# One INFO summary line per run, with phase timings (2026-12-07: the step logged nothing of its
# own, so a 6.4-minute wait before the first lab fill could not be attributed from the log)
# ---------------------------------------------------------------------------

def _phase_clock(lab, mark=5.0, quote=2.0, order=1.0):
    """A fake clock that advances ``mark`` s for the book's mark, ``quote`` s per prelude quote
    and ``order`` s per submitted order."""
    clk = {"t": 0.0}
    b = lab["broker"]
    orig_both, orig_quote, orig_submit = b.get_account_and_positions, b.get_live_quote_price, b.submit_order

    async def both():
        clk["t"] += mark
        return await orig_both()

    async def one_quote(sym):
        clk["t"] += quote
        return await orig_quote(sym)

    async def submit(intent):
        clk["t"] += order
        return await orig_submit(intent)

    b.get_account_and_positions, b.get_live_quote_price, b.submit_order = both, one_quote, submit
    return clk


def _summaries(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == ls_mod.logger.name and r.levelname == "INFO" and r.getMessage().startswith("lab sleeves:")]


def test_a_run_with_work_logs_one_summary_with_counts_and_phase_timings(lab, caplog):
    clk = _phase_clock(lab)
    with caplog.at_level("INFO", logger=ls_mod.logger.name):
        rep = run(lab, clock=lambda: clk["t"], deadline_s=10_000.0)
    assert rep.ran and len(lab["broker"].orders) == 6           # LOSERS 2 + EW 4
    t = rep.timings
    assert t["mark_s"] == pytest.approx(5.0) and t["positions_marked"] == 0
    assert t["quotes_s"] == pytest.approx(8.0) and (t["quotes_fetched"], t["quotes_needed"]) == (4, 4)
    assert t["orders_s"] == pytest.approx(6.0) and t["step_s"] == pytest.approx(19.0)
    lines = _summaries(caplog)
    assert len(lines) == 1, lines
    line = lines[0]
    assert "2 sleeves, 2 with work, 6 orders submitted (filled 6), 0 deferred" in line
    assert "mark 5.0 s (0 positions), ledger reads 0.0 s, quotes 8.0 s (4 of 4)" in line
    assert t["ledger_reads_s"] == pytest.approx(0.0)
    assert "orders 6.0 s; step 19.0 s (session 2027-01-04)" in line
    # The timings reach the status file the operator reads (report.to_dict()).
    status = json.loads((ls_mod.sleeves_dir(lab["out"]) / ls_mod.STATUS_FILE).read_text())
    assert status["timings"]["quotes_fetched"] == 4


def test_summary_counts_rejects_and_skips_separately(lab, caplog):
    lab["broker"].reject = {"BBB"}
    with caplog.at_level("INFO", logger=ls_mod.logger.name):
        run(lab)
    line = _summaries(caplog)[0]
    assert "6 orders submitted (filled 4, rejected 2)" in line


def test_a_prelude_cut_run_still_logs_the_summary_with_its_deferrals(lab, caplog):
    clk = {"t": 0.0}
    _tick_quotes(lab, clk, 100.0)
    with caplog.at_level("INFO", logger=ls_mod.logger.name):
        rep = run(lab, clock=lambda: clk["t"], deadline_s=150.0)
    line = _summaries(caplog)[0]
    # EW was never planned (no "orders" row), LOSERS was planned and both its orders deferred.
    assert "2 sleeves, 1 with work, 0 orders submitted (deferred 2), 2 deferred" in line
    assert "(2 of 4)" in line and rep.timings["quotes_fetched"] == 2


def test_a_run_with_no_work_logs_one_short_line_and_no_timings(lab, caplog):
    run(lab)
    run(lab)  # both sleeves done for the fill day
    caplog.clear()
    with caplog.at_level("INFO", logger=ls_mod.logger.name):
        rep = run(lab)
    assert rep.timings == {}
    assert _summaries(caplog) == [
        "lab sleeves: 2 sleeves, none with work this cycle (session 2027-01-04): nothing marked or quoted"]


def test_a_gated_run_logs_no_summary(lab, caplog, monkeypatch):
    monkeypatch.setattr(settings, "LAB_SLEEVES_ENABLED", False, raising=False)
    with caplog.at_level("INFO", logger=ls_mod.logger.name):
        run(lab)
    assert _summaries(caplog) == []


def test_summary_line_never_invents_a_missing_timing():
    rep = ls_mod.LabSleeveReport(True, None, "2027-01-04T15:30:00+00:00", session_date="2027-01-04")
    rep.timings = {"mark_s": float("nan")}
    line = ls_mod.summary_line(rep)
    assert "mark n/a (n/a positions)" in line and "quotes n/a (n/a of n/a)" in line
    assert "0 orders submitted (none)" in line


def test_br26_007_lab_db_reads_are_timed_apart_from_the_mark(lab, monkeypatch):
    """Batch review 26 br007: a slow lab-DB read must not read as a slow mark."""
    clk = _phase_clock(lab)
    import execution.forward_test_sleeves as fts

    real = fts.sleeve_income_by_strategy

    def slow_income(store, ids):
        clk["t"] += 30.0
        return real(store, ids)

    # lab_sleeves imports it inside run_lab_sleeves, so patch it where it is defined.
    monkeypatch.setattr(fts, "sleeve_income_by_strategy", slow_income)
    rep = run(lab, clock=lambda: clk["t"], deadline_s=10_000.0)
    assert rep.timings["mark_s"] == pytest.approx(5.0)
    assert rep.timings["ledger_reads_s"] == pytest.approx(30.0)


def test_br26_006_orders_that_never_reached_the_broker_are_not_counted_as_submitted(lab, caplog, monkeypatch):
    """Batch review 26 br006: an exception before the broker answered (here every BBB
    order) is reported as "not sent", never as a submission."""
    from execution.order_manager import OrderManager

    real = OrderManager.submit_order_with_idempotency

    async def flaky(self, intent, *a, **k):
        if str(intent.symbol).upper() == "BBB":
            raise RuntimeError("pre-submit failure")
        return await real(self, intent, *a, **k)

    monkeypatch.setattr(OrderManager, "submit_order_with_idempotency", flaky)
    with caplog.at_level("INFO", logger=ls_mod.logger.name):
        run(lab)
    line = _summaries(caplog)[0]
    assert "4 orders submitted (filled 4), 2 not sent (error 2), 0 deferred" in line


def test_br26_006_kill_switch_refusal_is_not_sent(lab, caplog, monkeypatch):
    from execution.kill_switch import KillSwitchActiveError
    from execution.order_manager import OrderManager

    async def refused(self, intent, *a, **k):
        raise KillSwitchActiveError("active")

    monkeypatch.setattr(OrderManager, "submit_order_with_idempotency", refused)
    with caplog.at_level("INFO", logger=ls_mod.logger.name):
        run(lab)
    line = _summaries(caplog)[0]
    assert " 0 orders submitted (" in line and "not sent (kill_switch " in line
