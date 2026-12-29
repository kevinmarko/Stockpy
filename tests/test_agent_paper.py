"""The agent paper test's runner, step and status CLI (study A1, execution/agent_paper.py).

These run the REAL agent ledger, broker, order manager and risk gate (root
conftest's per-test database file); only the quote call and the clocks are
faked. What matters most: neither arm can gain from order, price, cash or a
crash, and the study reads nothing it should not.
"""
from __future__ import annotations

import ast
import asyncio
import json
import random
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from data import paper_account_store as pas
from db_config import session_scope
from execution import agent_paper as ap
from execution import agent_paper_rules as rules
from execution import fmp_paper_broker as fpb
from execution import paper_agent_ledger
from execution.agent_paper_ids import ARMS, PICKS, TWIN
from execution.kill_switch import GlobalKillSwitch, KillSwitchActiveError
from settings import settings

DAY = date(2027, 1, 4)          # Monday, the first session
TUE = DAY + timedelta(days=1)
T0 = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)   # 10:00 ET
REPO = Path(__file__).resolve().parent.parent


class _DTMeta(type):
    def __instancecheck__(cls, obj):
        return isinstance(obj, datetime)


class World:
    """Quotes, clock and dashboard of a small fake market."""

    def __init__(self, out):
        self.out, self.now = out, T0
        self.quotes, self.raise_for, self.quote_calls = {}, set(), []
        self.rows, self.observe = [], []
        self.stamp = None

    def fetch(self, symbol):
        self.quote_calls.append(symbol)
        if symbol in self.raise_for:
            raise RuntimeError("quote down")
        price = self.quotes.get(symbol)
        if callable(price):
            price = price()
        if price is None:
            return []
        return [{"symbol": symbol, "price": price, "marketCap": 5e10,
                 "timestamp": (self.stamp or self.now).timestamp()}]

    def at(self, hour, minute=0, day=DAY):
        """ET wall time (January: UTC-5)."""
        self.now = datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc) + timedelta(hours=5)
        return self

    def run(self, **kw):
        kw.setdefault("pacer", NoPacer())
        return asyncio.run(ap.run_agent_paper(
            dashboard_rows=self.rows, observe_rows=self.observe, output_dir=self.out, now=self.now, **kw))

    def dir(self, day=DAY):
        return ap.session_dir(day, self.out)

    def packet(self, day=DAY):
        return json.loads((self.dir(day) / "packet.json").read_text())

    def decide(self, buys=(), sells=(), day=DAY, **over):
        packet = self.packet(day)
        record = {
            "session": day.isoformat(), "decided_at": self.now.isoformat(), "model": "claude-opus-x",
            "model_source": "cli_result", "prompt_sha256": "0" * 64, "packet_hash": packet["packet_hash"],
            "attempt": 1, "decision": {
                "packet_hash": packet["packet_hash"], "summary": "s",
                "buys": [{"symbol": s, "reason": "r"} for s in buys],
                "sells": [{"symbol": s, "reason": "r"} for s in sells]},
        }
        record.update(over)
        (self.dir(day) / "decision.json").write_text(json.dumps(record))

    def held(self, arm):
        store = paper_agent_ledger.open_agent_store()
        try:
            return {r["symbol"]: r["qty"] for r in store.open_positions_by_strategy([arm]).get(arm, [])}
        finally:
            store.release()

    def orders(self, arm=None):
        store = paper_agent_ledger.open_agent_store()
        try:
            with session_scope(store.Session) as db:
                q = db.query(pas.PaperOrder).order_by(pas.PaperOrder.timestamp)
                return [(o.strategy_id, o.side, o.symbol, round(o.filled_qty, 6), o.filled_avg_price)
                        for o in q if arm in (None, o.strategy_id)]
        finally:
            store.release()

    def books(self):
        store = paper_agent_ledger.open_agent_store()
        try:
            return ap.read_books(store, self.now)
        finally:
            store.release()

    def checked(self, *symbols, day=DAY):
        store = paper_agent_ledger.open_agent_store()
        try:
            store.mark_corporate_action_checked(symbols, day.isoformat(), "split")
        finally:
            store.release()


class NoPacer:
    async def wait_for_slot(self):
        return None


def row(symbol, score, *, signal="BUY", price=100.0, atr=2.0, sector=None):
    return {"Symbol": symbol, "Action Signal": signal, "Score": score, "Price": price, "ATR": atr,
            "sector": sector or f"Sector {symbol}"}


@pytest.fixture()
def world(tmp_path, monkeypatch):
    w = World(tmp_path / "out")
    for key, value in {
        "ADVISORY_ONLY": False, "PAPER_TRADING": True, "AGENT_PAPER_ENABLED": True,
        "PAPER_AGENT_ARM_CASH": 25_000.0, "FORWARD_TEST_SKIP_REGIME_GATES": True,
        "PAPER_CORPORATE_ACTIONS_ENABLED": True, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS": 900,
    }.items():
        monkeypatch.setattr(settings, key, value)

    import execution.extended_quotes as eq
    import execution.kill_switch as ks
    import execution.risk_gate as rg

    # xdist workers share OUTPUT_DIR: a real KILL_SWITCH file would stop other tests.
    monkeypatch.setattr(ks, "KILL_SWITCH_FILE", tmp_path / "KILL_SWITCH")
    monkeypatch.setattr(ks, "SOFT_HALT_FILE", tmp_path / "SOFT_HALT")

    def session(now, market_open=None, label=""):
        minutes = (now - timedelta(hours=5)).hour * 60 + (now - timedelta(hours=5)).minute
        return "regular" if 570 <= minutes < 960 else "post"

    monkeypatch.setattr(eq, "paper_session_or_regular", session)

    class FakeDT(datetime, metaclass=_DTMeta):
        @classmethod
        def now(cls, tz=None):
            return w.now.astimezone(tz) if tz else w.now.replace(tzinfo=None)

    monkeypatch.setattr(pas, "datetime", FakeDT)
    monkeypatch.setattr(fpb, "_wall_clock_utc", lambda: w.now)
    monkeypatch.setattr(rg, "_wall_clock_utc", lambda: w.now)
    monkeypatch.setattr(fpb, "time", types.SimpleNamespace(
        time=lambda: w.now.timestamp(), monotonic=lambda: 0.0, sleep=lambda s: None))
    monkeypatch.setattr(fpb, "_fetch_fill_quote", w.fetch)
    w.rows = [row("AAA", 90), row("BBB", 80), row("CCC", 70), row("DDD", 60), row("EEE", 50)]
    w.quotes = {s: 100.0 for s in ("AAA", "BBB", "CCC", "DDD", "EEE")}
    return w


def open_session(w, buys=("DDD", "AAA"), sells=(), day=DAY):
    """Packet at 10:00, decision, fills at 11:00."""
    w.at(10, day=day).run()
    w.decide(buys, sells, day=day)
    return w.at(11, day=day).run()


# ---------------------------------------------------------------------------
# A normal session
# ---------------------------------------------------------------------------

def test_packet_first_then_both_arms_fill_on_a_later_cycle(world):
    rep = world.run()
    assert rep.packet == "written" and world.orders() == []
    assert rules.verify_packet(world.packet())
    rep = world.at(10, 30).run()
    assert rep.entries == "no decision yet" and world.orders() == []
    world.decide(["DDD", "AAA"])
    rep = world.at(11).run()
    assert rep.ran and rep.reason is None, rep
    assert world.held(PICKS) == {"DDD": 24.0, "AAA": 24.0}
    assert world.held(TWIN) == {"AAA": 24.0, "BBB": 24.0, "CCC": 24.0}
    fills = json.loads((world.dir() / "fills.json").read_text())["orders"]
    assert len(fills) == 5 and {f["status"] for f in fills} == {"filled"}


def test_replaying_the_cycle_orders_nothing(world):
    open_session(world)
    before = world.orders()
    for minute in (0, 5, 30):
        world.at(11, minute).run()
    assert world.orders() == before


def test_the_plan_is_frozen_before_the_first_order_and_never_replanned(world, monkeypatch):
    world.run()
    world.decide(["DDD"])
    real = fpb.FMPPaperBroker.submit_order

    async def check(self, intent):
        assert (world.dir() / "plan.json").exists()
        return await real(self, intent)

    monkeypatch.setattr(fpb.FMPPaperBroker, "submit_order", check)
    world.at(11).run()
    plan = (world.dir() / "plan.json").read_text()
    # A changed decision file and dashboard after the freeze change nothing.
    world.decide(["EEE", "CCC"])
    world.rows = [row("EEE", 99)]
    world.at(12).run()
    assert (world.dir() / "plan.json").read_text() == plan
    assert world.held(PICKS) == {"DDD": 24.0}


def test_an_unreadable_plan_blocks_both_arms_and_is_not_rebuilt(world):
    world.run()
    world.decide(["DDD"])
    (world.dir() / "plan.json").write_text("{torn")
    rep = world.at(11).run()
    assert rep.entries.startswith("blocked") and world.orders() == []


# ---------------------------------------------------------------------------
# Crash and resume
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("crash_after", [0, 1, 2, 3, 4])
def test_a_crash_after_any_fill_resumes_without_a_double_fill(world, monkeypatch, crash_after):
    world.run()
    world.decide(["DDD", "AAA"])
    real, done = fpb.FMPPaperBroker.submit_order, []

    async def crashing(self, intent):
        if len(done) == crash_after:
            raise SystemExit("process died")
        res = await real(self, intent)
        done.append(intent)
        return res

    monkeypatch.setattr(fpb.FMPPaperBroker, "submit_order", crashing)
    with pytest.raises(SystemExit):
        world.at(11).run()
    assert len(world.orders()) == crash_after
    monkeypatch.setattr(fpb.FMPPaperBroker, "submit_order", real)
    world.quotes = {s: 104.0 for s in world.quotes}  # the frozen quantities stand
    world.at(11, 30).run()
    assert world.held(PICKS) == {"DDD": 24.0, "AAA": 24.0}
    assert world.held(TWIN) == {"AAA": 24.0, "BBB": 24.0, "CCC": 24.0}
    assert len(world.orders()) == 5


def test_a_crash_between_the_fill_and_its_answer_is_not_resent(world, monkeypatch):
    world.run()
    world.decide(["AAA"])
    real = fpb.FMPPaperBroker.submit_order

    async def die_after_booking(self, intent):
        await real(self, intent)
        raise SystemExit("died after the ledger booked it")

    monkeypatch.setattr(fpb.FMPPaperBroker, "submit_order", die_after_booking)
    with pytest.raises(SystemExit):
        world.at(11).run()
    monkeypatch.setattr(fpb.FMPPaperBroker, "submit_order", real)
    world.at(11, 5).run()
    want = [(PICKS, "buy", "AAA"), (TWIN, "buy", "AAA"), (TWIN, "buy", "BBB"), (TWIN, "buy", "CCC")]
    assert sorted(o[:3] for o in world.orders()) == want
    fills = json.loads((world.dir() / "fills.json").read_text())["orders"]
    assert sorted((f["arm"], f["side"], f["symbol"]) for f in fills if f["status"] == "filled") == want


def test_fills_are_reconciled_from_the_ledger_once(world):
    open_session(world, buys=("AAA",))
    path = world.dir() / "fills.json"
    full = json.loads(path.read_text())["orders"]
    path.unlink()                                  # as if killed before it was written
    world.at(10, day=TUE).run()
    back = json.loads(path.read_text())["orders"]
    keys = ("arm", "symbol", "side", "status", "client_order_id", "filled_qty", "fill_price")
    assert sorted([o[k] for k in keys] for o in back) == sorted([o[k] for k in keys] for o in full)
    text = path.read_text()
    world.at(11, day=TUE).run()
    assert path.read_text() == text


# ---------------------------------------------------------------------------
# No valid decision: no entries in either arm, exits still run
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("over", [
    {"session": "2027-01-05"},
    {"packet_hash": "f" * 64},
    {"decision": {"packet_hash": "x", "buys": [], "sells": [], "summary": ""}},
    {"decision": None},
    {"decision": "buy everything"},
])
def test_an_invalid_decision_means_no_entries_in_either_arm(world, over):
    world.run()
    world.decide(["AAA"], **over)
    rep = world.at(11).run()
    assert rep.ran and world.orders() == [] and not (world.dir() / "plan.json").exists()


def test_a_decision_for_an_unknown_symbol_is_rejected_on_read(world):
    world.run()
    world.decide(["ZZZ"])
    assert "unknown_symbol" in world.at(11).run().entries
    assert world.orders() == []


def test_a_tampered_packet_blocks_both_arms(world):
    world.run()
    world.decide(["AAA"])
    packet = world.packet()
    packet["candidates"][0]["score"] = 1.0
    (world.dir() / "packet.json").write_text(json.dumps(packet))
    assert "verify" in world.at(11).run().entries
    assert world.orders() == []


def test_yesterdays_decision_is_never_reused(world):
    open_session(world, buys=("DDD",))
    tuesday = DAY + timedelta(days=1)
    world.at(10, day=tuesday).run()
    (world.dir(tuesday) / "decision.json").write_text((world.dir(DAY) / "decision.json").read_text())
    n = len(world.orders())
    assert "another session" in world.at(11, day=tuesday).run().entries
    assert len(world.orders()) == n


def test_no_entries_after_the_cutoff_even_with_a_decision(world):
    world.run()
    world.decide(["AAA"])
    rep = world.at(15, 45).run()
    assert "cutoff" in rep.entries and world.orders() == []


def test_half_day_cutoff():
    assert ap.entry_cutoff(date(2027, 11, 26)).time().hour == 12   # day after Thanksgiving
    assert ap.entry_cutoff(DAY).time().hour == 15


def test_shared_exits_run_in_both_arms_without_a_decision(world):
    open_session(world, buys=("AAA",))
    tuesday = DAY + timedelta(days=1)
    world.checked("AAA", "BBB", "CCC", "DDD", day=tuesday)
    world.rows[0]["Action Signal"] = "SELL"
    world.at(10, day=tuesday).run()
    assert "AAA" not in world.held(PICKS) and "AAA" not in world.held(TWIN)
    exits = [o for o in world.orders() if o[1] == "sell"]
    assert {o[0] for o in exits} == set(ARMS) and len({o[4] for o in exits}) == 1


def test_a_name_sold_today_is_not_bought_back_by_either_arm(world):
    open_session(world, buys=("AAA",))
    tuesday = DAY + timedelta(days=1)
    world.checked("AAA", "BBB", "CCC", "DDD", day=tuesday)
    world.rows[0]["Action Signal"] = "SELL"
    world.at(10, day=tuesday).run()
    world.rows[0]["Action Signal"] = "BUY"
    # Rebuild the packet so AAA is a candidate again.
    (world.dir(tuesday) / "packet.json").unlink()
    world.at(10, 30, day=tuesday).run()
    world.decide(["AAA"], day=tuesday)
    world.at(11, day=tuesday).run()
    assert "AAA" not in world.held(PICKS) and "AAA" not in world.held(TWIN)


def test_agent_sells_only_its_own_arm(world):
    open_session(world, buys=("AAA",))
    tuesday = DAY + timedelta(days=1)
    world.checked("AAA", "BBB", "CCC", day=tuesday)
    open_session(world, buys=("EEE",), sells=("AAA",), day=tuesday)
    assert set(world.held(PICKS)) == {"EEE"}
    assert "AAA" in world.held(TWIN)


# ---------------------------------------------------------------------------
# Arm symmetry
# ---------------------------------------------------------------------------

def test_both_arms_fill_a_shared_symbol_at_one_price_even_if_the_quote_moves(world):
    ticks = iter(range(1000))
    world.quotes["AAA"] = lambda: 100.0 + next(ticks)
    open_session(world, buys=("AAA",))
    prices = [o[4] for o in world.orders() if o[2] == "AAA"]
    assert len(prices) == 2 and prices[0] == prices[1]


@pytest.mark.parametrize("how", ["missing", "raises", "stale"])
def test_an_unpriceable_shared_symbol_is_skipped_in_both(world, how):
    world.run()
    world.decide(["AAA", "BBB"])
    if how == "missing":
        world.quotes["AAA"] = None
    elif how == "raises":
        world.raise_for.add("AAA")
    else:
        real = world.fetch

        def fetch(symbol):
            out = real(symbol)
            if symbol == "AAA":
                out[0]["timestamp"] -= 5000
            return out

        fpb._fetch_fill_quote = fetch  # restored by the fixture's monkeypatch
    world.at(11).run()
    assert "AAA" not in world.held(PICKS) and "AAA" not in world.held(TWIN)
    assert "BBB" in world.held(PICKS) and "BBB" in world.held(TWIN)
    assert json.loads((world.dir() / "plan.json").read_text())["unpriceable"] == ["AAA"]


@pytest.mark.parametrize("how", ["no quote", "splits unchecked"])
def test_a_held_name_without_a_usable_price_holds_entries_in_both_arms(world, how):
    open_session(world, buys=("DDD",))                     # only picks holds DDD
    world.checked("AAA", "BBB", "CCC", *(["DDD"] if how == "no quote" else []), day=TUE)
    if how == "no quote":
        world.quotes["DDD"] = None
    world.rows += [row("FFF", 40), row("GGG", 30)]
    world.quotes.update(FFF=100.0, GGG=100.0)
    before = len(world.orders())
    world.at(10, day=TUE).run()
    world.decide(["EEE"], day=TUE)
    rep = world.at(11, day=TUE).run()
    assert len(world.orders()) == before
    assert rep.entries == "held for both arms this cycle: no usable price for DDD"
    row_ = ap.status(world.out, today=TUE)["sessions"][-1]
    assert any("DDD" in n and n.startswith(PICKS) for n in row_["not_filled"])
    assert any("DDD" in n and n.startswith(TWIN) for n in row_["not_filled"])
    # Usable again: both arms enter.
    world.quotes["DDD"] = 100.0
    world.checked("DDD", day=TUE)
    assert world.at(12, day=TUE).run().entries == "planned"
    assert "EEE" in world.held(PICKS) and "EEE" in world.held(TWIN)


def test_the_agents_sells_still_run_while_entries_are_held(world):
    open_session(world, buys=("AAA", "DDD"))
    world.checked("AAA", "BBB", "CCC", "DDD", day=TUE)
    world.quotes["DDD"] = None
    open_session(world, buys=("EEE",), sells=("AAA",), day=TUE)
    assert set(world.held(PICKS)) == {"DDD"} and "EEE" not in world.held(TWIN)


def test_a_planned_buy_whose_signal_turned_into_an_exit_is_skipped_in_both(world):
    world.run()
    world.decide(["AAA", "BBB"])
    world.rows[0]["Action Signal"] = "SELL"
    world.at(11).run()
    world.at(11, 30).run()
    assert not [o for o in world.orders() if o[2] == "AAA"]
    assert "BBB" in world.held(PICKS) and "BBB" in world.held(TWIN)
    fills = json.loads((world.dir() / "fills.json").read_text())["orders"]
    assert {(f["arm"], f["error"]) for f in fills if f["symbol"] == "AAA"} == {
        (a, "both arms: the signal is now an exit") for a in ARMS}


def test_a_rejected_first_order_holds_back_the_other_arm(world, monkeypatch):
    world.run()
    world.decide(["AAA"])
    real, seen = fpb.FMPPaperBroker.submit_order, []

    async def reject_first(self, intent):
        if intent.symbol == "AAA" and not seen:
            seen.append(intent)
            return self._error_result(intent.client_order_id, "no", fpb.OrderStatus.REJECTED)
        return await real(self, intent)

    monkeypatch.setattr(fpb.FMPPaperBroker, "submit_order", reject_first)
    world.at(11).run()
    assert "AAA" not in world.held(PICKS) and "AAA" not in world.held(TWIN)
    world.at(11, 30).run()  # retried for both
    assert "AAA" in world.held(PICKS) and "AAA" in world.held(TWIN)


def test_a_shared_gate_block_skips_the_symbol_in_both(world, monkeypatch):
    from execution.risk_gate import PreTradeRiskGate, RiskCheckResult

    world.run()
    world.decide(["AAA"])
    calls = []

    def once_blocked(self, intent, context):
        # Blocks only the SECOND arm's look at AAA: the first must not trade either.
        if intent.symbol == "AAA":
            calls.append(intent.strategy_id)
            if len(calls) == 2:
                return RiskCheckResult("stress_scenario", False, "blocked")
        return RiskCheckResult("stress_scenario", True, "")

    monkeypatch.setattr(PreTradeRiskGate, "stress_scenario_check", once_blocked)
    world.at(11).run()
    assert len(calls) == 2
    assert not [o for o in world.orders() if o[2] == "AAA"]
    assert "BBB" in world.held(TWIN)


def test_the_first_arm_alternates_by_session(world, monkeypatch):
    assert ap.arm_order(DAY) != ap.arm_order(DAY + timedelta(days=1))
    friday, monday = date(2027, 1, 8), date(2027, 1, 11)
    assert ap.arm_order(friday) != ap.arm_order(monday)
    sent, real = [], fpb.FMPPaperBroker.submit_order

    async def spy(self, intent):
        sent.append((intent.strategy_id, intent.symbol))
        return await real(self, intent)

    monkeypatch.setattr(fpb.FMPPaperBroker, "submit_order", spy)
    open_session(world, buys=("AAA", "DDD"))
    first, second = ap.arm_order(DAY)
    assert sent[:2] == [(first, "AAA"), (second, "AAA")]
    assert [a for a, _ in sent].index(PICKS) <= 1 and [a for a, _ in sent].index(TWIN) <= 1


def test_interleave():
    assert ap.interleave(["A", "B", "C"], ["C", "D"]) == ["A", "C", "B", "D"]
    assert ap.interleave([], ["X"]) == ["X"]


@pytest.mark.parametrize("late_at,pairs", [(1, 0), (2, 0), (3, 1), (4, 1)])
def test_neither_the_rate_limit_nor_the_deadline_splits_a_pair(world, late_at, pairs):
    """The order pacer's n-th wait outlasts the step deadline."""
    world.run()
    world.decide(["AAA", "BBB"])
    clock, waits = [0.0], [0]

    class Pacer:
        async def wait_for_slot(self):
            waits[0] += 1
            if waits[0] == late_at:
                clock[0] = 500.0

    rep = world.at(11).run(pacer=Pacer(), clock=lambda: clock[0], deadline_s=100.0)
    assert rep.deferred
    picks, twin = world.held(PICKS), world.held(TWIN)
    assert set(picks) == set(twin) and len(picks) == pairs
    world.at(12).run()                         # the rest is sent on the next cycle
    assert set(world.held(PICKS)) == {"AAA", "BBB"} and set(world.held(TWIN)) == {"AAA", "BBB", "CCC"}


def test_participation_cap_is_counted_per_arm(world, monkeypatch):
    """One arm's fill must not use up the other's share of the day's volume."""
    from execution import paper_liquidity

    monkeypatch.setattr(settings, "PAPER_FILL_MAX_ADV_PARTICIPATION", 0.05)
    monkeypatch.setattr(
        paper_liquidity, "get_liquidity",
        lambda s, need_market_cap=False: paper_liquidity.LiquidityInfo(
            symbol=s, adv_shares=600.0, adv_source="t", daily_vol=0.02))   # cap 30 shares, 2 x 24 > 30
    open_session(world, buys=("AAA",))
    assert world.held(PICKS)["AAA"] == world.held(TWIN)["AAA"] == 24.0


# ---------------------------------------------------------------------------
# Money: each arm its own
# ---------------------------------------------------------------------------

def test_arm_cash_adds_up_to_the_ledger_after_trades_and_costs(world):
    open_session(world, buys=("AAA", "DDD"))
    tuesday = DAY + timedelta(days=1)
    world.checked("AAA", "BBB", "CCC", "DDD", day=tuesday)
    world.quotes["AAA"] = 107.0
    world.rows[0]["Action Signal"] = "SELL"
    world.at(10, day=tuesday).run()
    books = world.books()
    assert books.cash_problem() is None
    assert sum(b.cash for b in books.arms.values()) == pytest.approx(books.ledger_cash, abs=1e-6)
    assert books.arms[PICKS].cash == pytest.approx(25_000 - 2400 + 24 * 7, abs=20)


@pytest.mark.parametrize("seed", [2, 3])
def test_books_and_fill_log_hold_through_random_splits_dividends_and_kills(world, monkeypatch, seed):
    rng, real = random.Random(seed), fpb.FMPPaperBroker.submit_order
    names = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG", "HHH"]
    world.quotes = {s: 100.0 for s in names}
    kills = 0
    for day in (DAY + timedelta(days=d) for d in (0, 1, 2, 3, 4, 7)):
        world.quotes = {s: p * (1 + rng.gauss(0, 0.03)) for s, p in world.quotes.items()}
        world.at(9, 32, day=day)
        store = paper_agent_ledger.open_agent_store()
        split, (num, den) = rng.choice(names), rng.choice([(3, 2), (1, 3), (2, 1)])
        store.apply_split(split, day.isoformat(), num, den)
        world.quotes[split] *= den / num
        store.accrue_dividend(rng.choice(names), day.isoformat(), 0.7, (day + timedelta(days=1)).isoformat())
        store.pay_due_dividends(day.isoformat())
        store.release()
        world.checked(*names, day=day)
        world.rows = [row(s, rng.uniform(1, 99), signal=rng.choice(["BUY", "BUY", "BUY", "HOLD", "SELL"]),
                          price=p, atr=p * 0.02) for s, p in world.quotes.items()]
        world.at(9, 35, day=day).run()
        held = [h["symbol"] for h in world.packet(day)["holdings"]]
        picks = [c["symbol"] for c in world.packet(day)["candidates"] if c["symbol"] not in held]
        world.decide(rng.sample(picks, min(len(picks), 3)), held[:1], day=day)
        budget = [rng.randint(0, 5)]

        async def killed(self, intent):
            budget[0] -= 1
            if budget[0] < 0:
                raise SystemExit("killed")
            return await real(self, intent)

        with monkeypatch.context() as m:
            m.setattr(fpb.FMPPaperBroker, "submit_order", killed)
            m.setattr(ap._Cycle, "write_fills", lambda self: None)
            try:
                world.at(11, day=day).run()
            except SystemExit:
                kills += 1
        world.at(12, day=day).run()
        world.at(15, 46, day=day).run()
        books = world.books()
        assert sum(b.cash for b in books.arms.values()) == pytest.approx(books.ledger_cash, abs=1e-4)
    logged = [o for f in ap.root_dir(world.out).glob("2027-*/fills.json")
              for o in json.loads(f.read_text())["orders"] if o["status"] == "filled"]
    assert kills and len(logged) == len(world.orders()) > 10


def test_an_arm_cannot_spend_the_other_arms_cash(world):
    store = paper_agent_ledger.open_agent_store()
    assert store.apply_fill("seed", "ZZZ", "buy", 230.0, 100.0, 0.0, strategy_id=PICKS)  # $2,000 left
    store.release()
    world.quotes["ZZZ"] = 100.0
    world.checked("ZZZ")
    open_session(world, buys=("AAA",))
    assert "AAA" not in world.held(PICKS)     # the ledger still has $27,000, the arm does not
    assert "AAA" in world.held(TWIN)
    fills = json.loads((world.dir() / "fills.json").read_text())["orders"]
    assert [f["error"] for f in fills if f["arm"] == PICKS and f["symbol"] == "AAA"] == ["arm_cash"]


def _shift_ledger_cash(usd):
    store = paper_agent_ledger.open_agent_store()
    with session_scope(store.Session) as db:
        db.query(pas.PaperAccount).filter(pas.PaperAccount.id == 1).update(
            {pas.PaperAccount.cash_balance: pas.PaperAccount.cash_balance + usd})
    store.release()


def test_entries_stop_when_the_cash_does_not_reconcile(world, caplog):
    world.run()
    world.decide(["AAA"])
    _shift_ledger_cash(-4321.0)
    rep = world.at(11).run()
    assert "add up" in rep.entries and world.orders() == []
    assert "321" not in rep.entries + caplog.text      # the gap could be one arm's result


def test_one_arms_losses_never_block_the_other_arm(world):
    """The pooled account would trip heat (6%) and the daily loss limit for both."""
    store = paper_agent_ledger.open_agent_store()
    assert store.apply_fill("seed", "ZZZ", "buy", 100.0, 100.0, 0.0, strategy_id=PICKS)
    store.release()
    world.checked("ZZZ")
    world.quotes["ZZZ"] = 100.0
    world.run()
    world.decide(["AAA"])
    world.quotes["ZZZ"] = 60.0                 # picks -$4,000: 16% of its account, 8% of the pool
    world.at(11).run()
    assert "AAA" not in world.held(PICKS)
    assert set(world.held(TWIN)) == {"AAA", "BBB", "CCC"}


def test_start_of_day_equity_is_per_arm(world):
    open_session(world)
    files = sorted((ap.root_dir(world.out) / "start_of_day").glob("*/*.json"))
    assert [f.parent.name for f in files] == ["picks", "twin"]
    assert [json.loads(f.read_text())["equity"] for f in files] == [25_000.0, 25_000.0]


# ---------------------------------------------------------------------------
# Exits on held names
# ---------------------------------------------------------------------------

def test_a_name_missing_from_the_dashboard_uses_the_live_quote_stop_only(world):
    open_session(world, buys=("AAA",))
    tuesday = DAY + timedelta(days=1)
    world.rows = [row("EEE", 50)]
    world.checked("AAA", "BBB", "CCC", day=tuesday)
    world.at(10, day=tuesday).run()
    assert "AAA" in world.held(PICKS)          # no row: no signal exit, price above the stop
    world.quotes["AAA"] = 94.9                 # entry 100, ATR 2: stop at 95
    world.at(10, 30, day=tuesday).run()
    assert "AAA" not in world.held(PICKS) and "AAA" not in world.held(TWIN)


def test_an_observe_only_row_gives_the_signal_exit(world):
    open_session(world, buys=("AAA",))
    tuesday = DAY + timedelta(days=1)
    world.checked("AAA", "BBB", "CCC", "DDD", day=tuesday)
    world.rows, world.observe = [row("EEE", 50)], [row("AAA", 10, signal="RISK REDUCE")]
    world.at(10, day=tuesday).run()
    assert "AAA" not in world.held(PICKS) and "AAA" not in world.held(TWIN)


def test_a_ten_for_one_split_neither_fires_nor_disables_the_stop(world):
    open_session(world, buys=("AAA",))
    tuesday = DAY + timedelta(days=1)
    store = paper_agent_ledger.open_agent_store()
    world.at(9, 35, day=tuesday)
    assert store.apply_split("AAA", tuesday.isoformat(), 10, 1)["status"] == "applied"
    store.release()
    world.checked("AAA", "BBB", "CCC", day=tuesday)
    world.quotes["AAA"] = 10.0
    world.at(10, day=tuesday).run()
    assert world.held(PICKS)["AAA"] == world.held(TWIN)["AAA"] == 240.0
    holding = world.books().arms[PICKS].get("AAA")
    assert (holding.entry_price, holding.entry_atr) == (pytest.approx(10.0), pytest.approx(0.2))
    world.quotes["AAA"] = 9.4                  # the scaled stop is 9.5
    world.at(10, 30, day=tuesday).run()
    assert "AAA" not in world.held(PICKS) and "AAA" not in world.held(TWIN)


def test_the_stop_waits_until_splits_were_checked_today(world):
    """A 3-for-2 split not applied yet looks like a 33% fall."""
    open_session(world, buys=("AAA",))
    tuesday = DAY + timedelta(days=1)
    world.quotes["AAA"] = 66.7
    rep = world.at(10, day=tuesday).run()
    assert "AAA" in world.held(PICKS) and any("AAA" in n for n in rep.stop_checks_skipped)
    world.checked("AAA", day=tuesday)
    world.at(10, 30, day=tuesday).run()
    assert "AAA" not in world.held(PICKS)


def test_the_stop_fires_below_half_the_entry_once_splits_are_checked(world):
    open_session(world, buys=("AAA",))
    world.checked("AAA", "BBB", "CCC", day=TUE)
    world.quotes["AAA"] = 45.0
    world.at(10, day=TUE).run()
    rep = world.at(10, 5, day=TUE).run()                   # the second sighting confirms it
    assert "AAA" not in world.held(PICKS) and "AAA" not in world.held(TWIN)
    assert rep.stop_checks_skipped == []


def test_no_path_sells_a_name_whose_splits_are_not_checked(world):
    """A 10:1 split not applied yet: 24 old shares at the new price is a false -90%."""
    open_session(world, buys=("AAA", "DDD"))
    world.checked("BBB", "CCC", day=TUE)
    world.quotes.update(AAA=10.0, DDD=10.0)
    world.rows[0]["Action Signal"] = "SELL"                # AAA: signal exit, both arms
    before = world.orders()
    rep = open_session(world, sells=("DDD",), buys=(), day=TUE)     # DDD: the agent's sell
    assert world.orders() == before
    deferred = {(o["arm"], o["symbol"]) for o in rep.orders if o["status"] == "deferred"}
    assert deferred == {(PICKS, "AAA"), (TWIN, "AAA"), (PICKS, "DDD")}
    notes = ap.status(world.out, today=TUE)["sessions"][-1]["not_filled"]
    assert f"{PICKS} sell DDD: deferred: splits not checked today" in notes
    # Checked and applied: both sells go out on the new share count.
    store = paper_agent_ledger.open_agent_store()
    for symbol in ("AAA", "DDD"):
        assert store.apply_split(symbol, TUE.isoformat(), 10, 1)["status"] == "applied"
    store.release()
    world.checked("AAA", "DDD", day=TUE)
    world.at(12, day=TUE).run()
    sold = {(o[0], o[2]): (o[3], o[4]) for o in world.orders() if o[1] == "sell"}
    assert set(sold) == deferred and all(q == 240.0 and 9.9 < px < 10.1 for q, px in sold.values())
    assert ap.status(world.out, today=TUE)["sessions"][-1]["not_filled"] == []


def test_a_shared_name_defers_in_both_arms_even_if_one_bought_it_today(world):
    world.rows[3]["Action Signal"] = "HOLD"
    store = paper_agent_ledger.open_agent_store()
    assert store.apply_fill("old", "ZZZ", "buy", 10.0, 100.0, 0.0, strategy_id=PICKS)
    world.at(10, day=TUE)
    assert store.apply_fill("new", "ZZZ", "buy", 10.0, 100.0, 0.0, strategy_id=TWIN)
    store.release()
    world.rows.append(row("ZZZ", 10, signal="SELL"))
    world.quotes["ZZZ"] = 100.0
    rep = world.run()
    assert {o["arm"] for o in rep.orders if o["status"] == "deferred"} == set(ARMS)
    assert world.held(PICKS) == world.held(TWIN) == {"ZZZ": 10.0}
    world.checked("ZZZ", day=TUE)
    world.at(10, 30, day=TUE).run()
    assert world.held(PICKS) == world.held(TWIN) == {}


def test_an_agent_sell_never_checked_is_reported_as_expired(world):
    open_session(world, buys=("DDD",))
    world.checked("AAA", "BBB", "CCC", day=TUE)
    open_session(world, buys=(), sells=("DDD",), day=TUE)
    wednesday = TUE + timedelta(days=1)
    world.checked("AAA", "BBB", "CCC", "DDD", day=wednesday)
    world.at(10, day=wednesday).run()
    assert "DDD" in world.held(PICKS)                      # good for its session only
    s = ap.status(world.out, today=wednesday)
    line = f"{PICKS} sell DDD: expired: splits not checked that session"
    assert line in s["sessions"][1]["not_filled"] and line in ap.format_status(s)


@pytest.mark.parametrize("checked", [False, True])
def test_the_packet_gives_no_return_for_a_name_not_checked_for_splits(world, checked):
    open_session(world, buys=("DDD",))
    world.checked("AAA", "BBB", "CCC", *(["DDD"] if checked else []), day=TUE)
    world.rows[3]["Price"] = 10.0
    world.at(10, day=TUE).run()
    (h,) = world.packet(TUE)["holdings"]
    if checked:
        assert h["price"] == 10.0 and h["unrealised_return"] == pytest.approx(-0.9, abs=0.01)
    else:
        assert h["price"] is None and h["unrealised_return"] is None


def test_the_stop_fires_below_half_the_entry_on_the_entry_day(world):
    open_session(world, buys=("AAA",))
    world.quotes["AAA"] = 45.0
    world.at(12).run()
    world.at(12, 30).run()
    assert "AAA" not in world.held(PICKS)


def test_every_skipped_stop_check_is_reported(world, monkeypatch):
    world.rows[3]["ATR"] = float("nan")                   # DDD gets no stop
    open_session(world, buys=("AAA", "DDD"))
    world.checked("AAA", "BBB", "DDD", day=TUE)            # CCC not checked
    world.quotes["BBB"] = None
    skipped = world.at(10, day=TUE).run().stop_checks_skipped
    assert sorted(skipped) == [
        f"{PICKS} DDD: no ATR at entry", f"{TWIN} BBB: no live quote", f"{TWIN} CCC: splits not checked today"]
    # Split checks off: the ratio guard stays, and says so.
    monkeypatch.setattr(settings, "PAPER_CORPORATE_ACTIONS_ENABLED", False)
    world.quotes["AAA"] = 45.0
    rep = world.at(10, 30, day=TUE).run()
    assert f"{PICKS} AAA: price not confirmed by a second quote" in rep.stop_checks_skipped
    rep = world.at(11, day=TUE).run()
    assert "AAA" in world.held(PICKS) and f"{PICKS} AAA: price implausible against entry" in rep.stop_checks_skipped


# ---------------------------------------------------------------------------
# A price below half the entry needs a second sighting
# ---------------------------------------------------------------------------

NOT_CONFIRMED = "price not confirmed by a second quote"


def _tuesday(world, buys=("AAA", "DDD")):
    """Both arms hold AAA, picks DDD, twin BBB and CCC; Tuesday's splits are checked."""
    open_session(world, buys=buys)
    world.checked("AAA", "BBB", "CCC", "DDD", day=TUE)


def _sightings(world):
    return json.loads((ap.root_dir(world.out) / ap.UNCONFIRMED_FILE).read_text())


def test_one_bad_print_sells_nothing_and_holds_both_arms(world):
    _tuesday(world)
    world.rows[3]["Action Signal"] = "HOLD"                # DDD: no buy for the twin, so the plan need not wait
    world.at(9, 35, day=TUE).run()
    world.decide(["EEE"], ["AAA"], day=TUE)                # the agent sells AAA
    world.rows[3]["Action Signal"] = "SELL"                # DDD: signal exit
    before = world.orders()
    world.quotes.update(AAA=10.0, DDD=10.0)
    rep = world.at(10, day=TUE).run()
    assert world.orders() == before
    assert {(o["arm"], o["symbol"], o["why"]) for o in rep.orders if o["status"] == "deferred"} == {
        (PICKS, "AAA", "agent_sell"), (PICKS, "DDD", "signal_sell")}
    assert {o["error"] for o in rep.orders if o["status"] == "deferred"} == {f"deferred: {NOT_CONFIRMED}"}
    assert {f"{a} AAA: {NOT_CONFIRMED}" for a in ARMS} <= set(rep.stop_checks_skipped)
    assert rep.entries == "held for both arms this cycle: no usable price for AAA, DDD"
    # A good price again: cleared, sales and entries go on, nothing sold at 10.
    world.quotes.update(AAA=100.0, DDD=100.0)
    world.at(10, 30, day=TUE).run()
    assert _sightings(world) == {}
    assert set(world.held(PICKS)) == {"EEE"} and "AAA" in world.held(TWIN)
    assert all(o[4] > 90 for o in world.orders())
    # The next low price is a first sighting again.
    world.quotes["BBB"] = 10.0
    world.at(11, day=TUE).run()
    assert "BBB" in world.held(TWIN)


def test_a_real_crash_is_confirmed_by_a_later_cycle_only(world):
    _tuesday(world)
    world.quotes["AAA"] = 40.0
    world.at(10, day=TUE).run()
    world.at(10, 4, day=TUE).run()                         # too soon
    assert "AAA" in world.held(PICKS) and "AAA" in world.held(TWIN)
    world.quotes["AAA"] = None
    world.at(10, 20, day=TUE).run()                        # no quote: neither confirms nor clears
    assert list(_sightings(world)) == ["AAA"] and not _sightings(world)["AAA"].get("confirmed")
    world.quotes["AAA"] = 41.0
    world.at(10, 21, day=TUE).run()
    assert "AAA" not in world.held(PICKS) and "AAA" not in world.held(TWIN)
    world.at(10, 40, day=TUE).run()
    assert _sightings(world) == {}                         # nobody holds it: dropped


def test_the_same_print_does_not_confirm_itself(world):
    _tuesday(world)
    world.quotes["AAA"] = 40.0
    world.stamp = world.at(10, day=TUE).now
    world.run()
    world.at(10, 10, day=TUE).run()
    assert "AAA" in world.held(PICKS)
    world.at(18, day=TUE).run()                            # nor does it become the day's mark
    assert ap.read_marks(world.out)[-1]["arms"][PICKS]["nav"] is None
    world.stamp = None
    world.at(10, day=TUE + timedelta(days=1))
    world.checked("AAA", "BBB", "CCC", "DDD", day=TUE + timedelta(days=1))
    world.run()
    assert "AAA" not in world.held(PICKS)


def test_half_the_entry_of_either_arm_waits_in_both(world):
    store = paper_agent_ledger.open_agent_store()
    for arm, price in ((PICKS, 100.0), (TWIN, 60.0)):
        assert store.apply_fill(f"seed-{arm}", "ZZZ", "buy", 10.0, price, 0.0, strategy_id=arm)
    store.release()
    world.rows.append(row("ZZZ", 1, signal="SELL"))
    world.quotes["ZZZ"] = 40.0                             # below half for picks only
    world.checked("ZZZ")
    world.run()
    assert world.held(PICKS) == world.held(TWIN) == {"ZZZ": 10.0}
    world.at(10, 30).run()
    assert world.held(PICKS) == world.held(TWIN) == {}


@pytest.mark.parametrize("content", ["{torn", "[]", '{"AAA": 3}', '{"AAA": {"first_seen": "soon"}}'])
def test_unreadable_sightings_start_again(world, content):
    _tuesday(world)
    world.quotes["AAA"] = 40.0
    world.at(10, day=TUE).run()
    (ap.root_dir(world.out) / ap.UNCONFIRMED_FILE).write_text(content)
    world.at(11, day=TUE).run()
    assert "AAA" in world.held(PICKS)
    world.at(11, 30, day=TUE).run()
    assert "AAA" not in world.held(PICKS)


def test_sightings_that_cannot_be_saved_never_sell(world, monkeypatch):
    _tuesday(world)
    world.quotes["AAA"] = 40.0
    real = ap.lab_files.replace_atomic

    def full_disk(path, text):
        if path.name == ap.UNCONFIRMED_FILE:
            raise OSError("disk full")
        real(path, text)

    monkeypatch.setattr(ap.lab_files, "replace_atomic", full_disk)
    for hour in (10, 11, 12):
        assert world.at(hour, day=TUE).run().ran
    assert "AAA" in world.held(PICKS)


def test_an_unapplied_split_is_no_sighting(world):
    open_session(world, buys=("AAA",))
    world.checked("BBB", "CCC", day=TUE)
    world.quotes["AAA"] = 10.0
    for minute in (0, 10):
        rep = world.at(10, minute, day=TUE).run()
        assert f"{PICKS} AAA: splits not checked today" in rep.stop_checks_skipped
    world.checked("AAA", day=TUE)
    world.at(10, 20, day=TUE).run()                        # the first sighting after the check
    assert "AAA" in world.held(PICKS)
    world.at(10, 30, day=TUE).run()
    assert "AAA" not in world.held(PICKS)


def test_an_unconfirmed_price_never_sizes_a_buy(world):
    """AAA, held by the twin, prints 10: 240 shares would be frozen into the plan.
    Dropping it instead would cost only the agent's arm its buy, so the plan waits."""
    open_session(world, buys=("DDD",))
    world.checked("AAA", "BBB", "CCC", "DDD", day=TUE)
    world.at(10, day=TUE).run()
    world.decide(["AAA", "EEE"], day=TUE)
    world.quotes["AAA"] = 10.0
    rep = world.at(11, day=TUE).run()
    path = world.dir(TUE) / "plan.json"
    assert not path.exists() and rep.entries == f"plan waits: AAA: {NOT_CONFIRMED}"
    world.quotes["AAA"] = 100.0                            # it was a bad print
    world.at(12, day=TUE).run()
    plan = json.loads(path.read_text())
    assert [(b["symbol"], b["qty"]) for b in plan["buys"][PICKS]] == [("AAA", 24.0), ("EEE", 24.0)]
    assert {"AAA", "EEE"} <= set(world.held(PICKS))


def test_a_price_without_a_quote_time_confirms_nothing(world, monkeypatch):
    _tuesday(world)
    world.quotes["AAA"] = 40.0
    monkeypatch.setattr(ap, "quote_time", lambda memo, symbol: None)
    for minute in (0, 10, 20):
        world.at(10, minute, day=TUE).run()
    assert "AAA" in world.held(PICKS)


def test_an_unconfirmed_holding_leaves_no_start_of_day_equity(world, monkeypatch):
    """The study's own 0.5% limit on unpriced equity, not the main account's setting."""
    _tuesday(world)
    monkeypatch.setattr(settings, "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION", 1.0)
    before = {p: p.read_text() for p in (ap.root_dir(world.out) / "start_of_day").glob("*/*.json")}
    world.quotes["AAA"] = 40.0
    world.at(10, day=TUE).run()
    assert {p: p.read_text() for p in (ap.root_dir(world.out) / "start_of_day").glob("*/*.json")} == before


def test_an_abandoned_cycle_saves_no_sighting(world, monkeypatch):
    _tuesday(world)
    world.quotes["AAA"] = 40.0
    alive = {"now": True}
    real = ap.quote_time

    def then_abandoned(memo, symbol):
        alive["now"] = False
        return real(memo, symbol)

    monkeypatch.setattr(ap, "quote_time", then_abandoned)
    world.at(10, day=TUE).run(may_persist=lambda: alive["now"])
    assert not (ap.root_dir(world.out) / ap.UNCONFIRMED_FILE).exists()


def test_the_mark_waits_for_the_second_sighting_too(world):
    """Also when only after-close cycles are left."""
    _tuesday(world)
    world.at(15, 30, day=TUE).run()
    world.quotes["AAA"] = 40.0
    n = len(world.orders())
    world.stamp = world.at(16, 5, day=TUE).now - timedelta(minutes=6)
    assert world.run().marked
    mark = ap.read_marks(world.out)[-1]
    assert [mark["arms"][a]["nav"] for a in ARMS] == [None, None]
    assert mark["arms"][PICKS]["price_not_confirmed"] == ["AAA"]
    world.stamp = world.at(16, 35, day=TUE).now - timedelta(minutes=35)
    assert world.run().marked and len(world.orders()) == n
    mark = ap.read_marks(world.out)[-1]
    assert mark["arms"][PICKS]["nav"] == pytest.approx(25_000 - 24 * 60, abs=5)


def test_a_sighting_counts_while_the_kill_switch_is_on(world):
    _tuesday(world)
    world.quotes["AAA"] = 40.0
    GlobalKillSwitch().activate("test")
    world.at(10, day=TUE).run()
    GlobalKillSwitch().deactivate()
    world.at(10, 30, day=TUE).run()
    assert "AAA" not in world.held(PICKS)


def test_an_agent_sell_never_confirmed_is_reported_as_expired(world):
    _tuesday(world, buys=("DDD",))
    world.rows[3]["Action Signal"] = "HOLD"                # no buy for the twin
    world.at(15, day=TUE).run()
    world.decide([], ["DDD"], day=TUE)
    world.quotes["DDD"] = 40.0
    world.at(15, 30, day=TUE).run()
    s = ap.status(world.out, today=TUE + timedelta(days=1))
    assert f"{PICKS} sell DDD: expired: {NOT_CONFIRMED}" in s["sessions"][1]["not_filled"]


# ---------------------------------------------------------------------------
# The study's own risk limits
# ---------------------------------------------------------------------------

def test_main_account_limits_do_not_move_the_study(world, monkeypatch):
    for key, value in {"MAX_PORTFOLIO_HEAT": 0.0, "DAILY_LOSS_LIMIT_PCT": 0.0, "MAX_POSITION_WEIGHT": 0.01,
                       "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION": 0.0}.items():
        monkeypatch.setattr(settings, key, value)
    store = paper_agent_ledger.open_agent_store()
    for arm in ARMS:                                       # a small open and daily loss
        assert store.apply_fill(f"seed-{arm}", "ZZZ", "buy", 10.0, 100.0, 0.0, strategy_id=arm)
    store.release()
    world.quotes["ZZZ"] = 100.0
    world.run()
    world.decide(["AAA"])
    world.quotes["ZZZ"] = 97.0
    world.at(11).run()
    assert "AAA" in world.held(PICKS)
    assert set(world.held(TWIN)) == {"AAA", "BBB", "ZZZ"}  # the seed counts as one of 3 new names


@pytest.mark.parametrize("seed_day,check", [(DAY, "daily_loss_limit"), (None, "portfolio_heat")])
def test_loosened_main_account_limits_do_not_free_an_arm(world, monkeypatch, seed_day, check):
    for key in ("MAX_PORTFOLIO_HEAT", "DAILY_LOSS_LIMIT_PCT"):
        monkeypatch.setattr(settings, key, 0.99)
    store = paper_agent_ledger.open_agent_store()
    assert store.apply_fill("seed", "ZZZ", "buy", 100.0, 100.0, 0.0, strategy_id=PICKS)
    store.release()
    # Daily loss: -3% today. Heat: -8%, all of it before today's first cycle.
    world.quotes["ZZZ"] = 100.0 if seed_day else 80.0
    world.run()
    world.decide(["AAA"])
    world.quotes["ZZZ"] = 92.0 if seed_day else 80.0
    rep = world.at(11).run()
    assert [o["error"] for o in rep.orders if o["arm"] == PICKS] == [check]
    assert "AAA" in world.held(TWIN)


def test_both_gates_get_the_study_limits(world, monkeypatch):
    import execution.risk_gate as rg

    seen, real = [], rg.PreTradeRiskGate.__init__

    def init(self, **kw):
        seen.append(kw)
        real(self, **kw)

    monkeypatch.setattr(rg.PreTradeRiskGate, "__init__", init)
    open_session(world, buys=("AAA",))
    assert {kw.get("side_effects", True) for kw in seen} == {True, False}
    assert all(kw["max_portfolio_heat"] == 0.06 and kw["daily_loss_limit_pct"] == 0.02
               and kw["max_position_size_pct"] == 1.0 and kw["enforce_market_hours"] is True for kw in seen)


# ---------------------------------------------------------------------------
# A decision that was never used
# ---------------------------------------------------------------------------

@pytest.fixture()
def pushes(monkeypatch):
    import alerting

    sent = []
    monkeypatch.setattr(alerting, "notify", lambda title, message, priority="default": sent.append(
        (title, message)) or True)
    return sent


def test_a_late_decision_is_listed_as_not_used_and_pushed_once(world, pushes):
    world.run()
    world.decide(["AAA"])
    world.at(15, 40)
    assert ap.status(world.out, now=world.now)["decisions_not_used"] == []    # could still trade
    world.at(15, 46).run()
    s = ap.status(world.out, now=world.now)
    assert s["decisions_not_used"] == ["2027-01-04"] and s["missed_decisions"] == []
    assert "never used: 2027-01-04" in ap.format_status(s)
    assert ap.status(world.out, today=TUE)["decisions_not_used"] == ["2027-01-04"]
    world.at(15, 55).run()
    world.at(18).run()
    ((title, message),) = pushes
    assert "not used" in title and "2027-01-04" in message and "$" not in message and "AAA" not in message


def test_the_first_cycle_after_the_close_pushes_too(world, pushes):
    world.run()
    world.decide(["AAA"])
    world.at(18).run()
    assert len(pushes) == 1


def test_a_half_day_uses_its_own_cutoff(world):
    friday = date(2027, 11, 26)
    world.at(10, day=friday).run()
    world.decide(["AAA"], day=friday)
    for hour, minute, want in ((12, 44, []), (12, 45, [friday.isoformat()])):
        s = ap.status(world.out, now=world.at(hour, minute, day=friday).now)
        assert s["decisions_not_used"] == want


def test_no_push_when_the_decision_was_used_or_is_missing(world, pushes):
    open_session(world, buys=("AAA",))
    world.at(15, 50).run()
    world.checked("AAA", "BBB", "CCC", day=TUE)
    world.at(10, day=TUE).run()
    world.at(15, 50, day=TUE).run()                        # no decision: the launcher's alert
    assert pushes == []
    s = ap.status(world.out, today=TUE + timedelta(days=1), now=world.now)
    assert s["decisions_not_used"] == [] and s["missed_decisions"] == [TUE.isoformat()]


def test_no_push_under_the_kill_switch_or_from_an_abandoned_cycle(world, pushes, monkeypatch):
    world.run()
    world.decide(["AAA"])
    GlobalKillSwitch().activate("test")
    world.at(15, 50).run()
    world.at(18).run()
    GlobalKillSwitch().deactivate()
    alive = {"now": True}
    real = ap.read_decision

    def then_abandoned(*args):
        alive["now"] = False
        return real(*args)

    with monkeypatch.context() as m:
        m.setattr(ap, "read_decision", then_abandoned)
        world.at(18, 5).run(may_persist=lambda: alive["now"])
    assert not alive["now"] and pushes == [] and not (world.dir() / ap.UNUSED_ALERT_FILE).exists()


def test_a_failing_push_never_stops_the_mark(world, monkeypatch):
    import alerting

    monkeypatch.setattr(alerting, "notify", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    world.run()
    world.decide(["AAA"])
    rep = world.at(15, 50).run()
    assert rep.marked and rep.ran and rep.reason is None


# ---------------------------------------------------------------------------
# The packet shows the agent nothing about the twin
# ---------------------------------------------------------------------------

def test_the_packet_never_names_a_twin_only_holding(world):
    open_session(world, buys=("DDD",))
    tuesday = DAY + timedelta(days=1)
    world.rows = [row("EEE", 50)]
    world.observe = [row(s, 99) for s in ("AAA", "BBB", "CCC", "DDD")]
    world.at(10, day=tuesday).run()
    packet = world.packet(tuesday)
    assert [c["symbol"] for c in packet["candidates"]] == ["EEE"]
    assert [(h["symbol"], h["signal"]) for h in packet["holdings"]] == [("DDD", "BUY")]
    assert not {"AAA", "BBB", "CCC"} & set(json.dumps(packet).replace('"', " ").split())


def test_an_outage_does_not_freeze_an_empty_packet(world):
    good, nan = world.rows, float("nan")
    for bad in ([row("AAA", 90, price=nan)], [row("AAA", nan)], [row("AAA", nan), row("BBB", 80, price=nan)],
                [row("AAA", 90, price=0.0)]):
        world.rows = bad
        assert "no row has both" in world.at(9, 35).run().packet
    world.rows = good
    assert world.at(10).run().packet == "written" and len(world.packet()["candidates"]) == 5


def test_a_real_day_without_buys_is_frozen(world):
    world.rows = [row("AAA", 10, signal="HOLD")]
    assert world.run().packet == "written" and world.packet()["candidates"] == []


def test_no_packet_without_dashboard_rows(world):
    world.rows = []
    world.run()
    assert not (world.dir() / "packet.json").exists()


# ---------------------------------------------------------------------------
# Marks
# ---------------------------------------------------------------------------

def test_a_null_mark_is_tried_again_until_both_arms_have_a_nav(world):
    """One failed quote used to lose the day."""
    open_session(world, buys=("AAA",))
    assert ap.read_marks(world.out) == []
    world.quotes["AAA"], world.quotes["BBB"] = 110.0, None
    assert world.at(15, 50).run().marked
    assert not world.at(15, 52).run().marked               # the same gap: no second line
    world.quotes["CCC"] = None
    assert world.at(15, 54).run().marked                   # another reason: recorded
    (first, second) = ap.read_marks(world.out)
    assert first["arms"][TWIN]["nav"] is None and first["arms"][TWIN]["unpriced"] == ["BBB"]
    assert first["arms"][TWIN]["n_positions"] == 3 and second["arms"][TWIN]["unpriced"] == ["BBB", "CCC"]
    assert ap.status(world.out, today=DAY)["marked_sessions"] == 0
    world.quotes.update(AAA=111.0, BBB=100.0, CCC=100.0)
    assert world.at(18).run().marked                       # after the close, with its own quotes
    marks = ap.read_marks(world.out)
    assert len(marks) == 3 and {m["date"] for m in marks} == {"2027-01-04"}
    assert marks[-1]["arms"][PICKS]["nav"] == pytest.approx(25_000 + 24 * 11, abs=5)
    assert ap.latest_marks(world.out) == {"2027-01-04": marks[-1]}
    s = ap.status(world.out, today=DAY)
    assert s["marked_sessions"] == 1 and s["null_marks"] == [] and s["sessions"][0]["marked"]


def test_a_usable_mark_is_never_replaced(world):
    open_session(world, buys=("AAA",))
    assert world.at(15, 50).run().marked
    before = (ap.root_dir(world.out) / ap.MARKS_FILE).read_text()
    for price in (150.0, None):
        world.quotes["AAA"] = price
        assert not world.at(15, 55).run().marked and not world.at(18).run().marked
    assert (ap.root_dir(world.out) / ap.MARKS_FILE).read_text() == before


def test_the_first_cycle_after_the_close_marks_and_orders_nothing(world):
    open_session(world, buys=("AAA",))
    n = len(world.orders())
    world.rows[0]["Action Signal"] = "SELL"
    world.stamp = datetime(2027, 1, 4, 20, 59, tzinfo=timezone.utc)
    assert world.at(18).run().marked and len(world.orders()) == n
    assert ap.read_marks(world.out)[0]["arms"][PICKS]["nav"] is not None


def test_a_quote_from_another_day_is_unpriced(world):
    open_session(world, buys=("AAA",))
    world.stamp = datetime(2026, 12, 31, 20, 59, tzinfo=timezone.utc)
    world.at(18).run()
    assert ap.read_marks(world.out)[0]["arms"][PICKS]["unpriced"] == ["AAA"]


def test_a_name_not_checked_for_splits_today_has_no_nav(world):
    """A 10:1 split not applied yet read as a false -8.6% day."""
    open_session(world, buys=("DDD",))
    world.at(15, 50).run()
    world.checked("AAA", "BBB", "CCC", day=TUE)
    world.quotes["DDD"] = 10.0
    world.at(15, 50, day=TUE).run()
    mark = ap.read_marks(world.out)[-1]
    assert mark["date"] == TUE.isoformat()
    assert mark["arms"][PICKS]["nav"] is None and mark["arms"][PICKS]["unpriced"] == ["DDD"]
    assert mark["arms"][TWIN]["nav"] is not None
    # Nor is that price ever the day's starting equity.
    sod = json.loads((ap.root_dir(world.out) / "start_of_day/picks/start_of_day_equity_agent.json").read_text())
    assert sod["session_date"] == DAY.isoformat() or sod["unpriced_symbols"] == ["DDD"]


def test_the_mark_after_the_close_uses_the_split_checks_too(world):
    open_session(world, buys=("DDD",))
    world.checked("AAA", "BBB", "CCC", day=TUE)
    world.at(18, day=TUE)
    world.stamp = world.now - timedelta(hours=2, minutes=1)
    assert world.run().marked
    assert ap.read_marks(world.out)[-1]["arms"][PICKS]["unpriced"] == ["DDD"]


def test_with_split_checks_switched_off_marks_still_have_a_nav(world, monkeypatch):
    open_session(world, buys=("DDD",))
    monkeypatch.setattr(settings, "PAPER_CORPORATE_ACTIONS_ENABLED", False)
    world.at(15, 50, day=TUE).run()
    assert ap.read_marks(world.out)[-1]["arms"][PICKS]["nav"] is not None


def test_no_nav_while_the_cash_does_not_add_up(world):
    open_session(world, buys=("AAA",))
    _shift_ledger_cash(-50.0)
    world.at(15, 50).run()
    (mark,) = ap.read_marks(world.out)
    assert [mark["arms"][a]["nav"] for a in ARMS] == [None, None] and mark["cash_problem"]


def test_changing_the_cash_setting_later_changes_no_book_and_no_nav(world, monkeypatch):
    open_session(world, buys=("AAA",))
    before = {a: b.cash for a, b in world.books().arms.items()}
    monkeypatch.setattr(settings, "PAPER_AGENT_ARM_CASH", 30_000.0)
    assert {a: b.cash for a, b in world.books().arms.items()} == before
    world.at(15, 50).run()
    (mark,) = ap.read_marks(world.out)
    assert mark["arms"][PICKS]["nav"] == pytest.approx(25_000, abs=5) and mark["cash_problem"] is None


def test_a_torn_mark_line_does_not_swallow_the_next(world):
    open_session(world, buys=("AAA",))
    (ap.root_dir(world.out) / ap.MARKS_FILE).write_text('{"date": "2027-01-0')
    world.at(15, 50).run()
    assert [m["date"] for m in ap.read_marks(world.out)] == ["2027-01-04"]


# ---------------------------------------------------------------------------
# Gates: nothing written, nothing ordered
# ---------------------------------------------------------------------------

def _nothing(world):
    url, _ = paper_agent_ledger.agent_ledger_url()
    return not world.out.exists() and (url is None or not paper_agent_ledger.database_exists(url))


def test_before_the_start_nothing_is_opened_or_written(world):
    world.at(11, day=date(2026, 12, 31))
    assert "before the study's start" in world.run().reason and _nothing(world)


def test_start_date_is_the_registered_one():
    assert ap.START_DATE == date(2027, 1, 4)


@pytest.mark.parametrize("key,value", [("ADVISORY_ONLY", True), ("AGENT_PAPER_ENABLED", False)])
def test_setting_gates_write_nothing(world, monkeypatch, key, value):
    monkeypatch.setattr(settings, key, value)
    assert not world.run().ran and _nothing(world)


def test_going_live_places_nothing(world, monkeypatch):
    from execution import broker_selection

    monkeypatch.setattr(broker_selection, "resolve_broker_backend", lambda: None)
    assert "going live" in world.run().reason and _nothing(world)


def test_abandoned_holiday_and_pre_market_write_nothing(world):
    world.run(may_persist=lambda: False)
    assert _nothing(world)
    world.at(8).run()
    assert _nothing(world)
    world.at(11, day=date(2027, 1, 18)).run()   # Martin Luther King Jr. Day
    assert _nothing(world)


def test_a_cycle_abandoned_before_the_orders_places_none(world):
    world.run()
    world.decide(["AAA"])
    alive = iter([True] * 3)
    world.at(11).run(may_persist=lambda: next(alive, False))
    assert world.orders() == []


def test_kill_switch_blocks_both_arms_including_exits(world):
    open_session(world, buys=("AAA",))
    n = len(world.orders())
    tuesday = DAY + timedelta(days=1)
    GlobalKillSwitch().activate("test")
    try:
        world.rows[0]["Action Signal"] = "SELL"
        assert world.at(10, day=tuesday).run().halted
        world.decide(["EEE"], day=tuesday)
        world.at(11, day=tuesday).run()
    finally:
        GlobalKillSwitch().deactivate()
    assert len(world.orders()) == n


def test_a_kill_switch_raised_mid_cycle_stops_everything(world, monkeypatch):
    from execution.order_manager import OrderManager

    world.run()
    world.decide(["AAA"])

    async def boom(self, *a, **k):
        raise KillSwitchActiveError("on")

    monkeypatch.setattr(OrderManager, "submit_order_with_idempotency", boom)
    rep = world.at(11).run()
    assert rep.halted and len(rep.orders) == 1 and world.orders() == []


@pytest.mark.parametrize("gate_enabled", [True, False])
def test_missing_macro_data_blocks_entries_in_both_arms(world, monkeypatch, gate_enabled):
    monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", gate_enabled)
    world.run()
    world.decide(["AAA"])
    dto = SimpleNamespace(data_unavailable=True, killSwitch=True, kill_switch=True, vix=None,
                          hmm_risk_off_probability=None)
    world.at(11).run(macro_dto=dto)
    assert world.orders() == []


def test_a_measured_risk_off_regime_does_not_veto_entries_but_the_kill_switch_does(world):
    """The regime vetoes are skipped as in the other sleeves; nothing else is."""
    from execution.forward_test_sleeves import sleeve_risk_skip_keeping_missing_macro as skip

    dto = SimpleNamespace(data_unavailable=False, killSwitch=True, kill_switch=True, vix=45.0,
                          hmm_risk_off_probability=0.99)
    assert skip(dto) == {"hmm_regime", "macro_kill_switch"}
    assert skip(SimpleNamespace(data_unavailable=True)) == {"hmm_regime"}
    world.run()
    world.decide(["AAA"])
    GlobalKillSwitch().activate("test")
    rep = world.at(11).run(macro_dto=dto)
    assert rep.halted and world.orders() == []
    GlobalKillSwitch().deactivate()
    world.at(11, 30).run(macro_dto=dto)
    assert "AAA" in world.held(PICKS) and "AAA" in world.held(TWIN)


@pytest.mark.parametrize("dto, expected", [
    (SimpleNamespace(data_unavailable=False, killSwitch=True), ["AAA", "BBB"]),
    (SimpleNamespace(data_unavailable=True, killSwitch=True), ["BBB"]),
    (None, ["BBB"]),
])
def test_candidates_skip_the_regime_veto_only_on_measured_macro_data(world, dto, expected):
    """AAA was BUY until the macro kill switch made it HOLD. CCC is a HOLD of
    its own, and the heat limit rewrote both columns of DDD."""
    world.rows = [row("AAA", 90, signal="HOLD"), row("BBB", 80),
                  row("CCC", 70, signal="HOLD"), row("DDD", 60, signal="AVOID (HEAT LIMIT)")]
    for r, pre in zip(world.rows, ["BUY", "BUY", "HOLD", "AVOID (HEAT LIMIT)"]):
        r["Action_Signal_Pre_Macro"] = pre
    world.run(macro_dto=dto)
    assert [c["symbol"] for c in world.packet()["candidates"]] == expected
    assert world.rows[0]["Action Signal"] == "HOLD"  # the cycle's rows are not edited


def test_a_broken_ledger_never_raises(world, monkeypatch):
    monkeypatch.setattr(ap, "read_books", lambda *a: (_ for _ in ()).throw(RuntimeError("db")))
    assert "failed" in world.run().reason


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------

def test_trades_stay_out_of_the_main_account_kelly_and_track_record(world):
    from data.paper_account_store import PaperAccountStore
    from execution.model_trade_policy import is_model_strategy
    from transactions_store import TransactionsStore

    open_session(world, buys=("AAA",))
    tuesday = DAY + timedelta(days=1)
    world.checked("AAA", "BBB", "CCC", "DDD", day=tuesday)
    world.rows[0]["Action Signal"] = "SELL"
    world.at(10, day=tuesday).run()            # closed trades exist now
    main = PaperAccountStore()
    try:
        assert main.open_positions_by_strategy(ARMS) == {}
        assert main.closed_trade_stats_by_strategy(list(ARMS) + ["main_pipeline"]) == {}
        assert main.get_account_and_positions()[1] == []     # main_pipeline's risk context
    finally:
        main.release()
    assert TransactionsStore().closed_trades_df().empty
    assert not any(is_model_strategy(a) for a in ARMS)


def test_ast_no_real_money_or_main_ledger_code():
    banned_modules = {"queue_builder", "agentic_cycle", "agentic_order_guard", "robin_stocks",
                      "transactions_store", "kelly", "feature_freeze_status", "main_orchestrator",
                      "model_trade_policy"}
    for name in ("agent_paper.py", "agent_paper_rules.py", "agent_paper_ids.py", "agent_paper_launch.py",
                 "paper_agent_ledger.py"):
        source = (REPO / "execution" / name).read_text()
        tree = ast.parse(source)
        parts = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                parts |= set((node.module or "").split(".")) | {a.name for a in node.names}
            elif isinstance(node, ast.Import):
                parts |= {p for a in node.names for p in a.name.split(".")}
        assert not parts & banned_modules, name
        for tool in ("place_equity_order", "review_equity_order", "place_option_order", "place_crypto_order"):
            assert tool not in source, name
    calls = {getattr(n.func, "attr", getattr(n.func, "id", None))
             for n in ast.walk(ast.parse(Path(ap.__file__).read_text())) if isinstance(n, ast.Call)}
    assert not calls & {"PaperAccountStore", "FMPPaperBroker"} and "open_agent_broker" in calls


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

def test_status_shows_operations_but_no_value_or_pnl(world):
    open_session(world, buys=("AAA",))
    world.quotes["AAA"] = 123.0
    world.at(15, 50).run()
    s = ap.status(world.out, today=DAY + timedelta(days=2))
    text = ap.format_status(s)
    assert s["missed_decisions"] == ["2027-01-05"] == s["missed_marks"]
    assert s["activity"][PICKS]["buys"] == 1 and s["activity"][TWIN]["buys"] == 3
    assert s["activity"][TWIN]["costs_usd"] > 0
    assert (s["activity"][PICKS]["closed"], s["activity"][PICKS]["open"]) == (0, 1)
    assert (s["activity"][TWIN]["closed"], s["activity"][TWIN]["open"]) == (0, 3)
    assert s["sessions"][0]["model"] == "claude-opus-x"
    (mark,) = ap.read_marks(world.out)
    blob = json.dumps(s) + text
    for arm in ARMS:
        for value in (mark["arms"][arm]["nav"], mark["arms"][arm]["cash"]):
            assert f"{value:.0f}" not in blob and f"{value:,.0f}" not in blob
    assert "123" not in blob
    keys = set()

    def walk(o):
        if isinstance(o, dict):
            keys.update(o)
            [walk(v) for v in o.values()]
        elif isinstance(o, list):
            [walk(v) for v in o]

    walk(s)
    assert not keys & {"nav", "cash", "equity", "pnl", "realized_pnl", "fill_price"}


def test_status_counts_only_sessions_where_both_arms_have_a_nav(world):
    open_session(world, buys=("DDD",))
    world.at(15, 50).run()
    world.checked("AAA", "BBB", "CCC", day=TUE)            # DDD, held by picks only, is not
    world.at(15, 50, day=TUE).run()
    s = ap.status(world.out, today=TUE)
    assert s["marked_sessions"] == 1 and s["missed_marks"] == []
    assert s["null_marks"] == [{"date": TUE.isoformat(), "reason": "no usable price: DDD"}]
    assert [r["marked"] for r in s["sessions"]] == [True, False]
    assert f"No NAV on {TUE.isoformat()}: no usable price: DDD" in ap.format_status(s)


def test_no_account_figure_reaches_logs_fills_or_status(world, monkeypatch, caplog):
    """Heat, daily loss and start-of-day equity are an arm's result: names only."""
    caplog.set_level("INFO")
    store = paper_agent_ledger.open_agent_store()
    assert store.apply_fill("seed", "ZZZ", "buy", 100.0, 100.0, 0.0, strategy_id=PICKS)
    store.release()
    world.quotes["ZZZ"] = 100.0
    world.run()
    world.decide(["AAA", "BBB"])
    world.quotes["ZZZ"] = 61.7                             # picks -$3,830
    real = fpb.FMPPaperBroker.submit_order

    async def refuse(self, intent):
        if intent.symbol == "BBB":
            return self._error_result(intent.client_order_id, "no: cash=$21,170.00, equity 98765.43",
                                      fpb.OrderStatus.REJECTED)
        if intent.symbol == "CCC":
            raise RuntimeError("equity 98765.43")
        return await real(self, intent)

    monkeypatch.setattr(fpb.FMPPaperBroker, "submit_order", refuse)
    world.at(11).run()
    fills = (world.dir() / "fills.json").read_text()
    errors = {(o["arm"], o["symbol"]): o.get("error") for o in json.loads(fills)["orders"]}
    assert errors[PICKS, "AAA"] in ("daily_loss_limit", "portfolio_heat")
    assert errors[TWIN, "BBB"] == "no: cash=#, equity #" and errors[TWIN, "CCC"] == "RuntimeError"
    s = ap.status(world.out, today=DAY)
    last = (ap.root_dir(world.out) / ap.LAST_RUN_FILE).read_text()
    from_order_manager = [r for r in caplog.records if r.name == "execution.order_manager"]
    logs = "\n".join(r.getMessage() for r in caplog.records if r not in from_order_manager)
    assert "PRE-TRADE GATE BLOCKED" in logs and "recorded" in logs
    blocks = settings.OUTPUT_DIR / "risk_gate_blocks.jsonl"
    mine = [ln for ln in blocks.read_text().splitlines() if "agent/" in ln] if blocks.exists() else []
    everything = "\n".join([logs, fills, last, json.dumps(s), ap.format_status(s), *mine])
    for leak in ("98765", "21,170", "25000.00", "25,000", "21170", "3,830", "3830", "15.3", "2.00%", "heat 1", "equity="):
        assert leak not in everything, leak


def test_status_costs_count_both_legs(world):
    open_session(world, buys=("AAA",))
    before = ap.status(world.out, today=DAY)["activity"][PICKS]["costs_usd"]
    world.rows[0]["Action Signal"] = "SELL"
    world.quotes["AAA"] = 150.0
    world.at(12).run()
    after = ap.status(world.out, today=DAY)["activity"][PICKS]
    assert after["sells"] == 1 and before < after["costs_usd"] < 20


def test_status_before_the_start(world, capsys):
    text = ap.format_status(ap.status(world.out, today=date(2026, 12, 22)))
    assert "Not started" in text and _nothing(world)


# ---------------------------------------------------------------------------
# The pipeline step
# ---------------------------------------------------------------------------

def test_step_skips_synthetic_and_dry_run_cycles_and_splits_the_row_sources(monkeypatch):
    from pipeline import production_steps as ps

    called = []

    async def fake(**kw):
        called.append(kw)
        return ap.AgentPaperReport(ran=True)

    monkeypatch.setattr(ap, "run_agent_paper", fake)
    monkeypatch.setattr(settings, "AGENT_PAPER_ENABLED", True)
    monkeypatch.setattr(ps, "_cycle_quote_book", lambda ctx: None)
    ctx = SimpleNamespace(
        force_account=True, macro_dto=None, dashboard_df=pd.DataFrame([row("AAA", 90)]),
        context_extras={ps._RULE_STUDY_OBSERVE_ROWS_KEY: pd.DataFrame([row("BBB", 10)])})
    monkeypatch.setattr(ps, "should_persist", lambda c: True)
    asyncio.run(ps.AgentPaperStep().run(ctx))
    ctx.force_account = False
    monkeypatch.setattr(ps, "should_persist", lambda c: False)
    asyncio.run(ps.AgentPaperStep().run(ctx))
    assert called == []
    monkeypatch.setattr(ps, "should_persist", lambda c: True)
    asyncio.run(ps.AgentPaperStep().run(ctx))
    (kw,) = called
    assert [r["Symbol"] for r in kw["dashboard_rows"]] == ["AAA"]
    assert [r["Symbol"] for r in kw["observe_rows"]] == ["BBB"]
    assert ctx.context_extras["agent_paper"]["ran"] is True
