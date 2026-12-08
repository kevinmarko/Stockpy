"""The forward-test sleeves across the paper-sleeves switch (PR 2).

Operator Q3 (2026-11-30): at the switch every forward-test SPY position on the
MAIN account is closed and the target is reopened on the paper-sleeves ledger,
the reopen only after main re-reads FLAT for that (sleeve, SPY) (F1: a capped
close must not leave a residual while the open lands). Plus: a switch-day
restart never trades twice, one pacer covers both ledgers, an unavailable
sleeves ledger means no entries while reductions still run on main, and a
sleeve never holds opposite signs across the ledgers.

Real ledgers: the main store is a per-test temp file, the sleeves store is the
conftest-redirected sleeves ledger; their guards run for real (the main one
refuses a sleeve entry once the switch date has passed). No network: fills at a
fixed price, the F7 price prewarm is patched.
"""
from __future__ import annotations

import asyncio
import tempfile

import pandas as pd
import pytest

import execution.forward_test_sleeves as fwd
from data.paper_account_store import PaperAccountStore
from execution import paper_sleeves_ledger as psl
from execution import sleeve_ledgers as slg
from settings import settings
from tests.test_strategy_forward_test import (  # noqa: F401 -- paper_env is a fixture
    NOW,
    _expected_orders,
    _FakeBroker,
    _macro,
    _spy,
    _yesterday_fill,
    paper_env,
)

PAST = "2020-01-06"


class _Pacer:
    def __init__(self):
        self.calls = 0

    async def wait_for_slot(self):
        self.calls += 1


class _CappedCloseBroker(_FakeBroker):
    """Fills only half of every risk-reducing SELL (a participation-capped close)."""

    async def submit_order(self, intent):
        from execution.broker_base import OrderResult, OrderStatus
        from execution.fmp_paper_broker import _short_kwargs

        held = {p.strategy_id: p.qty for p in self.store.get_open_positions()}
        if intent.side.value == "sell" and held.get(intent.strategy_id, 0.0) > 0:
            self.submitted.append(intent)
            half = round(intent.qty / 2.0, 6)
            self.store.apply_fill(client_order_id=intent.client_order_id, symbol=intent.symbol,
                                  side="sell", qty=half, fill_price=self.price,
                                  strategy_id=intent.strategy_id, **_short_kwargs(intent, self.price))
            return OrderResult(intent.client_order_id, "b1", OrderStatus.PARTIALLY_FILLED,
                               filled_qty=half, filled_avg_price=self.price)
        return await super().submit_order(intent)


@pytest.fixture
def ledgers(paper_env, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", True)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_STARTING_CASH", 1_000_000.0)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", None)
    # The quote seam the store marks through (in production the TTL-cached
    # get_latest_prices the runner prewarms once per cycle, F7).
    prewarm = []
    monkeypatch.setattr("data.paper_account_store._fetch_stock_prices",
                        lambda syms: prewarm.append(list(syms)) or {s: 500.0 for s in syms})
    main = PaperAccountStore(f"sqlite:///{tempfile.mkdtemp(prefix='fwd_main_')}/paper.db")
    sleeves = psl.open_sleeves_store()
    assert sleeves is not None
    return {"main": _FakeBroker(store=main), "sleeves": _FakeBroker(store=sleeves), "prewarm": prewarm}


def _run(main, sleeves=None, **kw):
    return asyncio.run(fwd.run_forward_tests(
        bars_by_symbol={"SPY": pd.DataFrame({"Close": _spy(end="2026-11-20")})},
        macro_dto=_macro(), now=NOW, broker=main, fetch_history=None,
        market_open=lambda _n: True, sleeves_broker=sleeves, **kw))


def _held(broker):
    return {p.strategy_id: p.qty for p in broker.store.get_open_positions()}


def _switch(monkeypatch):
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", PAST)


def _seed_on_main(ledgers):
    """A pre-switch cycle: every measured sleeve holds its target on main."""
    report = _run(ledgers["main"], ledgers["sleeves"])
    assert report.ran and report.ledger_mode == slg.MODE_MAIN
    assert ledgers["sleeves"].submitted == [] and _held(ledgers["sleeves"]) == {}
    held = _held(ledgers["main"])
    assert held
    return held


def test_before_the_switch_nothing_touches_the_sleeves_ledger(ledgers):
    _seed_on_main(ledgers)
    assert psl.switch_marker(engine=ledgers["main"].store.engine) is None


def test_switch_closes_main_and_reopens_the_target_on_the_sleeves_ledger(ledgers, monkeypatch):
    legacy = _seed_on_main(ledgers)
    n_seed = len(ledgers["main"].submitted)
    _switch(monkeypatch)
    pacer = _Pacer()
    report = _run(ledgers["main"], ledgers["sleeves"], pacer=pacer)
    assert report.ran, report.reason
    assert report.ledger_mode == slg.MODE_ROUTED
    # Main: every forward-test position closed, with the switch's close reason.
    assert {s: q for s, q in _held(ledgers["main"]).items() if q} == {}
    # (The fake broker skips the decision-context kwargs the real broker passes
    # to apply_fill, so the reason is read off the switch run's intents.)
    switch_main = ledgers["main"].submitted[n_seed:]
    assert switch_main
    assert {(i.decision_context or {}).get("close_reason") for i in switch_main} == {"ledger_switch"}
    # Sleeves ledger: the same target reopened (same price, same sleeve equity).
    reopened = _held(ledgers["sleeves"])
    assert reopened == pytest.approx(legacy)
    # F1: never opposite signs across the two ledgers.
    for sid, q in reopened.items():
        assert q * _held(ledgers["main"]).get(sid, 0.0) >= 0
    # The sticky marker is recorded, and one pacer covered both ledgers' orders.
    assert psl.switch_marker(engine=ledgers["main"].store.engine) is not None
    n_orders = len(ledgers["sleeves"].submitted) + len(ledgers["main"].submitted)
    assert pacer.calls == n_orders - n_seed  # the seed run used its own pacer
    # F9: the sleeves ledger's client order ids never collide with main's.
    main_ids = {i.client_order_id for i in ledgers["main"].submitted}
    assert not main_ids & {i.client_order_id for i in ledgers["sleeves"].submitted}
    # F7: the cycle's first quote read is the one prewarm over both ledgers' symbols.
    assert ledgers["prewarm"] and ledgers["prewarm"][0] == ["SPY"]


def test_switch_day_restart_never_trades_twice(ledgers, monkeypatch):
    _seed_on_main(ledgers)
    _switch(monkeypatch)
    _run(ledgers["main"], ledgers["sleeves"])
    n_main, n_slv = len(ledgers["main"].submitted), len(ledgers["sleeves"].submitted)
    held = (_held(ledgers["main"]), _held(ledgers["sleeves"]))
    # A daemon restart: brand-new brokers on the same two databases.
    main2 = _FakeBroker(store=PaperAccountStore(str(ledgers["main"].store.engine.url)))
    slv2 = _FakeBroker(store=psl.open_sleeves_store())
    again = _run(main2, slv2)
    assert again.ran
    assert main2.submitted == [] and slv2.submitted == []
    assert (_held(main2), _held(slv2)) == held
    assert len(ledgers["main"].submitted) == n_main and len(ledgers["sleeves"].submitted) == n_slv


def test_capped_switch_close_waits_for_main_to_read_flat(ledgers, monkeypatch):
    legacy = _seed_on_main(ledgers)
    longs = {s for s, q in legacy.items() if q > 0}
    assert longs, "the fixture needs a long sleeve"
    capped = _CappedCloseBroker(store=ledgers["main"].store)
    _switch(monkeypatch)
    report = _run(capped, ledgers["sleeves"])
    assert report.ran
    slv = _held(ledgers["sleeves"])
    for sid in longs:
        # Half closed on main; nothing opened on the sleeves ledger yet.
        assert _held(capped)[sid] == pytest.approx(legacy[sid] / 2.0, rel=1e-4)
        assert sid not in slv
        row = next(r for r in report.sleeves if r["strategy_id"] == sid)
        assert "not flat yet" in " ".join(o.get("error") or "" for o in row["orders"])
    # Next cycle (uncapped): the rest closes on main, then the target opens.
    _run(ledgers["main"], ledgers["sleeves"])
    for sid in longs:
        assert _held(ledgers["main"]).get(sid, 0.0) == 0.0
        assert _held(ledgers["sleeves"])[sid] == pytest.approx(legacy[sid])


def test_ledger_unavailable_means_no_entries_but_reductions_run_on_main(ledgers, monkeypatch):
    # A legacy book on main from earlier sessions: one long sleeve at twice its
    # target (main still accepts the fill before the switch date).
    sid, exp = next((s, e) for s, e in _expected_orders().items() if e > 0)
    target = exp * settings.FORWARD_TEST_SLEEVE_CASH / 500.0
    _yesterday_fill(ledgers["main"].store, client_order_id="legacy-1", symbol="SPY", side="buy",
                    qty=round(2 * target, 6), fill_price=500.0, strategy_id=sid)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", False)
    _switch(monkeypatch)
    report = _run(ledgers["main"], None)
    assert report.ran, report.reason
    assert report.ledger_mode == slg.MODE_ENTRIES_BLOCKED
    # No switch close and no entry anywhere: the only order reduces the
    # over-target legacy sleeve on main, to its target (not to flat).
    sent = ledgers["main"].submitted
    assert sent and all(i.side.value == "sell" and i.strategy_id == sid for i in sent), sent
    assert _held(ledgers["main"]) == {sid: pytest.approx(target, rel=1e-3)}
    assert all((i.decision_context or {}).get("close_reason") != "ledger_switch" for i in sent)
    # Every sleeve that wanted an entry says why it got none.
    flat = [r for r in report.sleeves if r["strategy_id"] != sid and r.get("target_qty")]
    assert flat and all("no sleeve entries" in (r.get("skip") or "") for r in flat), flat
    # Nothing marked: a blocked cycle never records the switch.
    assert psl.switch_marker(engine=ledgers["main"].store.engine) is None


def test_main_refuses_the_reopen_so_entries_never_land_on_main(ledgers, monkeypatch):
    # Without the runner's routing, the main ledger itself refuses a sleeve
    # entry after the switch (the PR 1 guard the routing relies on).
    _switch(monkeypatch)
    sid = next(iter(_expected_orders()))
    assert not ledgers["main"].store.apply_fill("x-open", "SPY", "buy", 1.0, 500.0, 0.0, strategy_id=sid)


# ── Exit dust (2026-12-08): emptying a ledger sells exactly what it holds ───


def _split(order_qty, main_q, slv_q):
    from execution import forward_test_sleeves as fts

    o = fts.PlannedOrder("forward_test/x", "sell", order_qty, False, True, 0.0)
    return [(leg.meta["ledger"], leg.qty) for leg in fts._split_by_ledger([o], main_q, slv_q, None)]


def test_full_exit_across_both_ledgers_sells_exact_holdings():
    from execution import sleeve_ledgers as slg

    main_q, slv_q = 3.0000009999997, 10.9374989999997
    legs = _split(main_q + slv_q, main_q, slv_q)
    assert legs == [(slg.MAIN, main_q), (slg.SLEEVES, slv_q)]


def test_dust_below_1e6_still_gets_a_positive_exit():
    from execution import sleeve_ledgers as slg

    dust = 9.9999999747524271e-07
    assert _split(dust, 0.0, dust) == [(slg.SLEEVES, dust)]


def test_partial_reduction_is_still_truncated_to_1e6():
    from execution import sleeve_ledgers as slg

    legs = _split(4.1234567891, 0.0, 10.0)
    assert legs == [(slg.SLEEVES, 4.123456)]
