"""The S3 rule-arm sleeves across the paper-sleeves switch (PR 2).

After the switch date a rule-arm sleeve's NEW entries open on the
paper-sleeves ledger; its legacy positions on the MAIN account exit there
(signal sell / ATR stop, same rules). main_pipeline's book (arm A's mirror,
the sector and daily caps' live entries) is still read from main. The 10%
main-cash reserve is dropped once entries are on their own ledger (S3
amendment 9), the capacity log rows carry their ledger, and one pacer covers
both ledgers' orders. An unavailable sleeves ledger blocks entries while exits
still run on main.

Real ledgers: a per-test temp main store and the conftest-redirected sleeves
store. No network: fills at fixed quotes, the store's mark seam is patched.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

import execution.rule_arm_sleeves as ras
from execution import paper_sleeves_ledger as psl
from execution import sleeve_ledgers as slg
from settings import settings
from tests.test_rule_arm_sleeves import (  # noqa: F401 -- fixtures
    LATER,
    LIVE_TAKEN,
    PRICES,
    _at,
    _cand,
    _capacity_lines,
    _FakeBroker,
    _held,
    _hold_rows,
    _Pacer,
    _payload,
    _pre_rebase_registry,
    _row,
    _run,
    _sleeve,
    paper_env,
    sid,
    wall,
)


@pytest.fixture
def ledgers(paper_env, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", True)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_STARTING_CASH", 1_000_000.0)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", None)
    monkeypatch.setattr("data.paper_account_store._fetch_stock_prices",
                        lambda syms: {s: PRICES[s] for s in syms if s in PRICES})
    main = _FakeBroker(PRICES)
    sleeves_store = psl.open_sleeves_store()
    assert sleeves_store is not None
    return {"main": main, "sleeves": _FakeBroker(PRICES, store=sleeves_store), "out": paper_env}


def _seed(ledgers):
    report = _run(ledgers["main"], sleeves_broker=ledgers["sleeves"])
    assert report.ran, report.reason
    assert report.ledger_mode == slg.MODE_MAIN
    assert report.main_cash_reserve_fraction == pytest.approx(ras.MAIN_PIPELINE_CASH_RESERVE_FRACTION)
    assert set(_held(ledgers["main"])[sid("A")]) == LIVE_TAKEN
    assert ledgers["sleeves"].submitted == []
    # Pre-switch capacity rows name the main ledger.
    assert {r.get("ledger") for r in _capacity_lines(ledgers["out"])} == {slg.MAIN}
    return report


def _switch_to_later(monkeypatch, wall):
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", "2020-01-06")
    _at(monkeypatch, wall, LATER)


def test_legacy_exits_on_main_and_new_entries_on_the_sleeves_ledger(ledgers, monkeypatch, wall):
    _seed(ledgers)
    n_main_seed = len(ledgers["main"].submitted)
    n_cap_seed = len(_capacity_lines(ledgers["out"]))
    _switch_to_later(monkeypatch, wall)
    rows = _hold_rows(PRICES, AAA=_row("AAA", 50.0, signal="SELL"))
    payload = _payload([_cand("HHH", sector="Energy", price=10.0)], decided=LATER - timedelta(minutes=1))
    pacer = _Pacer()
    report = _run(ledgers["main"], now=LATER, rows=rows, payload=payload,
                  sleeves_broker=ledgers["sleeves"], pacer=pacer)
    assert report.ran, report.reason
    assert report.ledger_mode == slg.MODE_ROUTED and report.ledger == slg.SLEEVES
    # S3 amendment 9: no main-cash reserve once entries are on their own ledger.
    assert report.main_cash_reserve_fraction == 0.0
    a = _sleeve(report, "A")
    assert {e["symbol"]: e["close_reason"] for e in a["exits"]} == {"AAA": "signal_sell"}
    # The legacy exit went to main; the new entry to the sleeves ledger.
    main_new = ledgers["main"].submitted[n_main_seed:]
    assert main_new and all(i.side.value == "sell" and i.symbol == "AAA" for i in main_new)
    slv = ledgers["sleeves"].submitted
    assert slv and all(i.side.value == "buy" for i in slv)
    assert "HHH" in _held(ledgers["sleeves"]).get(sid("A"), {})
    assert "AAA" not in _held(ledgers["main"])[sid("A")]
    assert {o.get("ledger") for o in a["orders"] if o["side"] == "sell"} == {slg.MAIN}
    # One pacer for both ledgers; F9: no shared client order id.
    assert pacer.calls == len(main_new) + len(slv)
    assert not ({i.client_order_id for i in ledgers["main"].submitted}
                & {i.client_order_id for i in slv})
    # The capacity rows of this cycle name the sleeves ledger.
    new_rows = _capacity_lines(ledgers["out"])[n_cap_seed:]
    assert new_rows and {r.get("ledger") for r in new_rows} == {slg.SLEEVES}
    # The switch marker is recorded on main.
    assert psl.switch_marker(engine=ledgers["main"].store.engine) is not None


def test_a_legacy_name_on_main_is_not_rebought_on_the_sleeves_ledger(ledgers, monkeypatch, wall):
    _seed(ledgers)
    _switch_to_later(monkeypatch, wall)
    # Live takes AAA again: every arm already holds it on main, so no arm buys
    # it on the sleeves ledger (one position per name per sleeve).
    payload = _payload([_cand("AAA", price=50.0)], decided=LATER - timedelta(minutes=1))
    report = _run(ledgers["main"], now=LATER, rows=_hold_rows(PRICES), payload=payload,
                  sleeves_broker=ledgers["sleeves"])
    assert report.ran, report.reason
    for arm_sid, names in _held(ledgers["sleeves"]).items():
        assert "AAA" not in names, arm_sid


def test_unavailable_sleeves_ledger_blocks_entries_but_exits_run_on_main(ledgers, monkeypatch, wall):
    _seed(ledgers)
    n_main_seed = len(ledgers["main"].submitted)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", False)
    _switch_to_later(monkeypatch, wall)
    rows = _hold_rows(PRICES, AAA=_row("AAA", 50.0, signal="SELL"))
    payload = _payload([_cand("HHH", sector="Energy", price=10.0)], decided=LATER - timedelta(minutes=1))
    report = _run(ledgers["main"], now=LATER, rows=rows, payload=payload, sleeves_broker=None)
    assert report.ran, report.reason
    assert report.ledger_mode == slg.MODE_ENTRIES_BLOCKED
    sent = ledgers["main"].submitted[n_main_seed:]
    assert sent and all(i.side.value == "sell" and i.symbol == "AAA" for i in sent)
    assert all("HHH" not in v for v in _held(ledgers["main"]).values())
    assert psl.switch_marker(engine=ledgers["main"].store.engine) is None
