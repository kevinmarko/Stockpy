"""Lab sleeve cycle speed (2026-12-20 cycle profile, plan
``.claude/lab_sleeve_cycle_speed_implementation_plan.md``).

1. A fill day is marked done in the cycle that fills it, when every order
   filled and the ledger's own quantities leave nothing to send
   (``done_reason == "settled_in_cycle"``), so the next cycle neither marks
   nor quotes the lab book just to find nothing to do.
2. The planning prelude reuses the cycle's own recent FMP /quote answer
   (``FMPPaperBroker.get_planning_quote`` -> ``CompositeProvider.peek_recent_fmp_quote``
   -> ``FMPProvider.peek_quote_payload``: no request), under the same validity
   and freshness rules as a fresh quote. Fills never reuse.

No network: fakes and monkeypatched ``fmp_client.quote`` only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from datetime import datetime, timezone

import pytest

from data import market_data as md
from data.market_data import FMPProvider, cycle_quote_reuse
from execution import lab_sleeves as ls_mod
from settings import settings
from tests import test_lab_sleeves as base
from tests.test_lab_sleeves import (
    EW,
    FILL,
    LOSERS,
    FakeLabBroker,
    FakeLabStore,
    held,
    run,
)

# The lab fixture (OUTPUT_DIR, eligibility, targets, fake broker), reused from the base file.
lab = base.lab

LATER = datetime(2027, 1, 4, 16, 30, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fix 1: settle in the same cycle
# ---------------------------------------------------------------------------

class SettlingStore(FakeLabStore):
    """The lab store with the table read the settle check uses (no mark)."""

    def __init__(self, broker, fail=False):
        super().__init__(broker)
        self.fail = fail
        self.reads = []

    def open_positions_by_strategy(self, ids):
        self.reads.append(list(ids))
        if self.fail:
            raise RuntimeError("database is locked")
        out = {}
        for (sid, sym), (q, avg) in self.broker.pos.items():
            if sid in ids and abs(q) > 0:
                out.setdefault(sid, []).append({"symbol": sym, "qty": q, "avg_entry_price": avg})
        return out


def _status(lab, sid):
    return json.loads(ls_mod.status_path(lab["out"], sid, FILL).read_text())


def _settling(lab, fail=False):
    lab["broker"].store = SettlingStore(lab["broker"], fail=fail)
    return lab["broker"].store


def test_all_filled_is_done_in_the_same_cycle(lab):
    store = _settling(lab)
    rep = run(lab)
    assert rep.ran, rep.reason
    for sid in (LOSERS, EW):
        st = _status(lab, sid)
        assert st["done"] and st["done_reason"] == "settled_in_cycle" and st["remaining"] == 0
        assert st["attempts"] == 1
        row = next(r for r in rep.sleeves if r["strategy_id"] == sid)
        assert row["settled_in_cycle"] is True
    assert sorted(store.reads) == sorted([[LOSERS], [EW]])
    assert held(lab["broker"], LOSERS) == {"AAA": 25.0, "BBB": 50.0}


def test_the_next_cycle_neither_marks_nor_quotes(lab):
    _settling(lab)
    run(lab)
    marks, quotes, orders = (len(lab["broker"].mark_calls), len(lab["broker"].quote_calls),
                             len(lab["broker"].orders))
    rep = run(lab, now=LATER)
    assert rep.ran
    assert "none with work" in rep.reason or "no lab sleeve has a plan or order" in rep.reason
    assert len(lab["broker"].mark_calls) == marks
    assert len(lab["broker"].quote_calls) == quotes
    assert len(lab["broker"].orders) == orders


def test_a_rejected_order_is_not_settled_and_the_retry_finishes_it(lab):
    _settling(lab)
    lab["broker"].reject = {"BBB"}
    run(lab)
    st = _status(lab, LOSERS)
    assert not st.get("done")
    lab["broker"].reject = set()
    run(lab, now=LATER)  # sends BBB, fills, settles in that same retry cycle
    st = _status(lab, LOSERS)
    assert st["done"] and st["done_reason"] == "settled_in_cycle"
    assert held(lab["broker"], LOSERS) == {"AAA": 25.0, "BBB": 50.0}


def test_a_failed_position_read_leaves_it_to_the_next_cycle(lab, caplog):
    _settling(lab, fail=True)
    with caplog.at_level(logging.DEBUG, logger="LabSleeves"):
        rep = run(lab)
    assert rep.ran, rep.reason
    assert not _status(lab, LOSERS).get("done")
    # The old path still closes it: the next cycle computes no orders.
    run(lab, now=LATER)
    st = _status(lab, LOSERS)
    assert st["done"] and "done_reason" not in st


def test_preview_never_settles(lab):
    store = _settling(lab)
    rep = run(lab, preview=True)
    assert rep.ran, rep.reason
    assert not ls_mod.status_path(lab["out"], LOSERS, FILL).exists() or not _status(lab, LOSERS).get("done")
    assert store.reads == []
    assert lab["broker"].orders == []


def test_without_the_table_read_the_old_two_cycle_path_is_unchanged(lab):
    """A store without open_positions_by_strategy (older fakes, any other store)
    is never settled early."""
    run(lab)
    assert not _status(lab, LOSERS).get("done")
    run(lab, now=LATER)
    assert _status(lab, LOSERS)["done"]


@pytest.mark.parametrize("statuses", [
    ["filled", "deferred: step deadline"],
    ["filled", "kill_switch"],
    ["filled", "partially_filled"],
    ["filled", "skipped: lack of cash"],
    ["filled", "error"],
    [],
])
def test_settle_check_requires_every_order_filled(statuses):
    class Store:
        def open_positions_by_strategy(self, ids):  # pragma: no cover - must not be reached
            raise AssertionError("read without all fills")

    results = [{"symbol": f"S{i}", "status": s} for i, s in enumerate(statuses)]
    ok = asyncio.run(ls_mod._settled_after_fills(Store(), LOSERS, {"target_qty": {"S0": 1.0}},
                                                 results, {}, 0.0))
    assert ok is False


def test_settle_check_is_false_while_the_ledger_still_differs():
    class Store:
        def open_positions_by_strategy(self, ids):
            return {LOSERS: [{"symbol": "AAA", "qty": 10.0, "avg_entry_price": 100.0}]}

    plan = {"target_qty": {"AAA": 10.0, "BBB": 5.0}}
    results = [{"symbol": "AAA", "status": "filled"}]
    ok = asyncio.run(ls_mod._settled_after_fills(Store(), LOSERS, plan, results,
                                                 {"AAA": 100.0, "BBB": 50.0}, 1000.0))
    assert ok is False


# ---------------------------------------------------------------------------
# Fix 2: the planning prelude reuses the cycle's own quotes
# ---------------------------------------------------------------------------

class PlanningBroker(FakeLabBroker):
    """Offers get_planning_quote; names in ``reusable`` come back reused."""

    def __init__(self, quotes, reusable):
        super().__init__(quotes)
        self.reusable = set(reusable)
        self.planning_calls = []

    async def get_planning_quote(self, sym):
        self.planning_calls.append(sym)
        if sym in self.reusable:
            return self.quotes.get(sym), True
        return await self.get_live_quote_price(sym), False


def test_prelude_counts_and_records_reused_quotes(lab, caplog):
    broker = PlanningBroker(lab["broker"].quotes, reusable={"AAA", "BBB"})
    lab["broker"] = broker
    with caplog.at_level(logging.INFO, logger="LabSleeves"):
        rep = run(lab)
    assert rep.ran, rep.reason
    assert set(broker.planning_calls) == {"AAA", "BBB", "CCC", "DDD"}
    assert sorted(broker.quote_calls) == ["CCC", "DDD"]          # only the names not reused asked FMP
    assert rep.timings["quotes_reused"] == 2 and rep.timings["quotes_fetched"] == 4
    plan = json.loads(ls_mod.plan_path(lab["out"], LOSERS, FILL).read_text())
    assert plan["quotes_reused"] == ["AAA", "BBB"]
    assert plan["target_qty"] == {"AAA": 25.0, "BBB": 50.0}       # same sizes as fresh quotes
    ew_plan = json.loads(ls_mod.plan_path(lab["out"], EW, FILL).read_text())
    assert ew_plan["quotes_reused"] == ["AAA", "BBB"]
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("lab sleeves:")]
    assert any("(4 of 4, 2 reused)" in m for m in lines)


def test_a_reused_quote_that_is_unusable_is_not_counted(lab):
    broker = PlanningBroker(dict(lab["broker"].quotes, AAA=None), reusable={"AAA"})
    lab["broker"] = broker
    rep = run(lab)
    assert rep.timings["quotes_reused"] == 0


# ---------------------------------------------------------------------------
# The memo peek: FMPProvider / CompositeProvider
# ---------------------------------------------------------------------------

def _payload(symbol, price=100.0, ts=None):
    return [{"symbol": symbol, "price": price, "timestamp": int(ts if ts is not None else time.time())}]


@pytest.fixture
def counted_quote(monkeypatch):
    calls = []

    def _quote(symbol):
        calls.append(symbol)
        return _payload(symbol.upper(), 100.0 + len(calls))

    monkeypatch.setattr("data.fmp_client.quote", _quote)
    return calls


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1_000_000.0}
    monkeypatch.setattr(md, "_wall_clock", lambda: now["t"])
    return now


class TestPeek:
    def test_peek_serves_a_recent_answer_without_a_request(self, counted_quote, clock):
        p = FMPProvider(api_key="test-key-abc123")
        p.get_latest_quote("AAPL")
        clock["t"] += 60
        hit = p.peek_quote_payload("aapl", 480)
        assert counted_quote == ["AAPL"]
        assert hit is not None and hit[0][0]["price"] == 101.0 and hit[1] == clock["t"] - 60

    def test_peek_returns_a_copy(self, counted_quote, clock):
        p = FMPProvider(api_key="test-key-abc123")
        p.get_latest_quote("AAPL")
        hit = p.peek_quote_payload("AAPL", 480)
        hit[0][0]["price"] = -1
        assert p.peek_quote_payload("AAPL", 480)[0][0]["price"] == 101.0

    def test_peek_misses_never_fetch_or_store(self, counted_quote, clock):
        p = FMPProvider(api_key="test-key-abc123")
        assert p.peek_quote_payload("AAPL", 480) is None
        assert counted_quote == []
        assert p.peek_quote_payload("AAPL", 480) is None

    @pytest.mark.parametrize("window", [0, -1, float("nan"), None, "x"])
    def test_no_window_means_no_peek(self, counted_quote, clock, window):
        p = FMPProvider(api_key="test-key-abc123")
        p.get_latest_quote("AAPL")
        assert p.peek_quote_payload("AAPL", window) is None

    def test_an_answer_older_than_the_window_is_not_served(self, counted_quote, clock):
        p = FMPProvider(api_key="test-key-abc123")
        p.get_latest_quote("AAPL")
        clock["t"] += 481
        assert p.peek_quote_payload("AAPL", 480) is None
        assert counted_quote == ["AAPL"]


def _composite_with(monkeypatch, fmp):
    comp = md.CompositeProvider.__new__(md.CompositeProvider)
    monkeypatch.setattr(md.CompositeProvider, "_effective_quote_provider", property(lambda self: fmp))
    return comp


class TestCompositePeek:
    def test_only_inside_a_cycle(self, monkeypatch, counted_quote, clock):
        fmp = FMPProvider(api_key="test-key-abc123")
        fmp.get_latest_quote("AAPL")
        comp = _composite_with(monkeypatch, fmp)
        assert comp.peek_recent_fmp_quote("AAPL") is None          # outside a cycle
        with cycle_quote_reuse(480):
            assert comp.peek_recent_fmp_quote("AAPL") is not None
        assert counted_quote == ["AAPL"]

    def test_not_when_fmp_does_not_serve_quotes(self, monkeypatch, counted_quote, clock):
        comp = _composite_with(monkeypatch, object())               # e.g. yfinance serves quotes
        with cycle_quote_reuse(480):
            assert comp.peek_recent_fmp_quote("AAPL") is None


# ---------------------------------------------------------------------------
# FMPPaperBroker.get_planning_quote
# ---------------------------------------------------------------------------

def _db_url() -> str:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    return f"sqlite:///{path}"


class _Peeker:
    def __init__(self, hit):
        self.hit = hit
        self.calls = []

    def peek_recent_fmp_quote(self, symbol):
        self.calls.append(symbol)
        return self.hit


@pytest.fixture
def paper_broker(monkeypatch):
    from execution.fmp_paper_broker import FMPPaperBroker

    monkeypatch.setattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900)
    fresh = []

    def _quote(symbol):
        fresh.append(symbol)
        return _payload(symbol, 200.0)

    monkeypatch.setattr("data.fmp_client.quote", _quote)
    return FMPPaperBroker(db_url=_db_url()), fresh


class TestPlanningQuote:
    def test_a_valid_reused_answer_makes_no_request(self, monkeypatch, paper_broker):
        broker, fresh = paper_broker
        peeker = _Peeker((_payload("AAPL", 150.0), time.time() - 30))
        monkeypatch.setattr(md, "get_provider", lambda: peeker)
        px, reused = asyncio.run(broker.get_planning_quote("AAPL"))
        assert (px, reused) == (150.0, True) and fresh == []

    def test_no_reused_answer_fetches_fresh(self, monkeypatch, paper_broker):
        broker, fresh = paper_broker
        monkeypatch.setattr(md, "get_provider", lambda: _Peeker(None))
        px, reused = asyncio.run(broker.get_planning_quote("AAPL"))
        assert (px, reused) == (200.0, False) and fresh == ["AAPL"]

    def test_a_reused_answer_past_the_fill_age_limit_is_refetched(self, monkeypatch, paper_broker):
        broker, fresh = paper_broker
        stale = (_payload("AAPL", 150.0, ts=time.time() - 901), time.time() - 30)
        monkeypatch.setattr(md, "get_provider", lambda: _Peeker(stale))
        px, reused = asyncio.run(broker.get_planning_quote("AAPL"))
        assert (px, reused) == (200.0, False) and fresh == ["AAPL"]

    @pytest.mark.parametrize("bad", [[{"price": 0}], [{"price": float("nan")}], [], None, "x"])
    def test_an_unusable_reused_answer_is_refetched(self, monkeypatch, paper_broker, bad):
        broker, fresh = paper_broker
        monkeypatch.setattr(md, "get_provider", lambda: _Peeker((bad, time.time())))
        px, reused = asyncio.run(broker.get_planning_quote("AAPL"))
        assert (px, reused) == (200.0, False) and fresh == ["AAPL"]

    def test_a_peek_that_raises_falls_back_to_a_fresh_quote(self, monkeypatch, paper_broker):
        broker, fresh = paper_broker

        def _boom():
            raise RuntimeError("provider init failed")

        monkeypatch.setattr(md, "get_provider", _boom)
        px, reused = asyncio.run(broker.get_planning_quote("AAPL"))
        assert (px, reused) == (200.0, False) and fresh == ["AAPL"]

    def test_live_quote_price_never_reads_the_memo(self, monkeypatch, paper_broker):
        broker, fresh = paper_broker
        peeker = _Peeker((_payload("AAPL", 150.0), time.time()))
        monkeypatch.setattr(md, "get_provider", lambda: peeker)
        assert asyncio.run(broker.get_live_quote_price("AAPL")) == 200.0
        assert peeker.calls == [] and fresh == ["AAPL"]
