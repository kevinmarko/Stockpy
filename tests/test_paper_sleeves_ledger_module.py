"""The signal-module sleeves across the paper-sleeves switch (PR 2).

After the switch date a module sleeve's NEW entries open on the paper-sleeves
ledger, while its legacy names on the MAIN account wind down where they are
held (plan §3): a leaver or a max-hold exit is sold on main, a legacy name still
in the top K is held on main and never re-bought on the sleeves ledger, and
max-hold counts from the legacy entry. The sleeve's free cash after the switch
is the sleeves ledger's. An unavailable sleeves ledger means no buys anywhere
while sells still run on main.

Real ledgers: a per-test temp main store and the conftest-redirected sleeves
store. No network: fills at fixed quotes, the store's mark seam is patched.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

import execution.module_sleeves as ms
from data.paper_account_store import PaperAccountStore
from execution import paper_sleeves_ledger as psl
from execution import sleeve_ledgers as slg
from settings import settings
from tests.test_module_sleeves import (  # noqa: F401 -- paper_env is a fixture
    NOW,
    QUOTES,
    _FakeBroker,
    _freeze_store_clock,
    _held,
    _Pacer,
    _run,
    paper_env,
)

SID = "module/graham_value"


@pytest.fixture
def ledgers(paper_env, monkeypatch, tmp_path):
    import tempfile

    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", True)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_STARTING_CASH", 1_000_000.0)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", None)
    monkeypatch.setattr("data.paper_account_store._fetch_stock_prices",
                        lambda syms: {s: QUOTES[s] for s in syms if s in QUOTES})
    main = PaperAccountStore(f"sqlite:///{tempfile.mkdtemp(prefix='mod_main_')}/paper.db")
    sleeves = psl.open_sleeves_store()
    assert sleeves is not None
    return {"main": _FakeBroker(QUOTES, store=main), "sleeves": _FakeBroker(QUOTES, store=sleeves),
            "out": tmp_path}


def _seed(ledgers):
    """Session 1 (before the switch): graham_value holds AAA and BBB on main."""
    report = _run(ledgers["main"], output_dir=ledgers["out"], sleeves_broker=ledgers["sleeves"])
    assert report.ran and report.ledger_mode == slg.MODE_MAIN
    assert _held(ledgers["main"])[SID] == {"AAA": 10.0, "BBB": 5.0}
    assert ledgers["sleeves"].submitted == []


def _after_switch(monkeypatch, days):
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", "2020-01-06")
    later = NOW + timedelta(days=days)
    _freeze_store_clock(monkeypatch, later)
    return later


def _row(report):
    return next(s for s in report.sleeves if s["strategy_id"] == SID)


def test_entries_open_on_sleeves_and_legacy_names_wind_down_on_main(ledgers, monkeypatch):
    _seed(ledgers)
    later = _after_switch(monkeypatch, 1)  # Tue 11-24
    # AAA stays in the top 2, BBB leaves it, CCC enters.
    scores = {"scores": {"graham_value": {"AAA": 0.9, "BBB": -0.5, "CCC": 0.8, "DDD": 0.1}}}
    pacer = _Pacer()
    report = _run(ledgers["main"], scores=scores, now=later, output_dir=ledgers["out"],
                  sleeves_broker=ledgers["sleeves"], pacer=pacer)
    assert report.ran, report.reason
    assert report.ledger_mode == slg.MODE_ROUTED
    main_held = _held(ledgers["main"]).get(SID, {})
    slv_held = _held(ledgers["sleeves"]).get(SID, {})
    # BBB (a leaver) sold where it was held: on main. AAA held on main, never
    # re-bought on the sleeves ledger. CCC, the new entry, on the sleeves ledger.
    assert main_held == {"AAA": 10.0}
    assert "AAA" not in slv_held and "BBB" not in slv_held
    assert slv_held == {"CCC": pytest.approx(500.0 / QUOTES["CCC"])}
    sells = [i for i in ledgers["main"].submitted if i.side.value == "sell" and i.strategy_id == SID]
    assert [i.symbol for i in sells] == ["BBB"]
    assert all(i.side.value == "buy" for i in ledgers["sleeves"].submitted)
    # Orders carry their ledger; one pacer covered both.
    ledgers_by_sym = {o["symbol"]: o.get("ledger") for o in _row(report)["orders"]}
    assert ledgers_by_sym["BBB"] == slg.MAIN and ledgers_by_sym["CCC"] == slg.SLEEVES
    n_seed = 4
    assert pacer.calls == len(ledgers["main"].submitted) - n_seed + len(ledgers["sleeves"].submitted)
    # F9: no client order id shared by the two ledgers.
    assert not ({i.client_order_id for i in ledgers["main"].submitted}
                & {i.client_order_id for i in ledgers["sleeves"].submitted})


def test_max_hold_counts_from_the_legacy_entry_on_main(ledgers, monkeypatch):
    _seed(ledgers)
    later = _after_switch(monkeypatch, 14)  # Mon 12-07: 10 weekdays after the main entry
    scores = {"scores": {"graham_value": {"AAA": 0.9, "BBB": 0.8, "CCC": 0.1, "DDD": 0.05}}}
    report = _run(ledgers["main"], scores=scores, now=later, output_dir=ledgers["out"],
                  sleeves_broker=ledgers["sleeves"])
    assert report.ran, report.reason
    reasons = {o["symbol"]: (o.get("close_reason"), o.get("ledger"))
               for o in _row(report)["orders"] if o["side"] == "sell"}
    assert reasons == {"AAA": (ms.CLOSE_MAX_HOLD, slg.MAIN), "BBB": (ms.CLOSE_MAX_HOLD, slg.MAIN)}
    assert SID not in _held(ledgers["main"])
    # Not re-bought that session on either ledger; the next names open on sleeves.
    slv = _held(ledgers["sleeves"]).get(SID, {})
    assert "AAA" not in slv and "BBB" not in slv and set(slv) == {"CCC", "DDD"}


def test_sleeve_cash_after_the_switch_is_the_sleeves_ledgers(ledgers, monkeypatch):
    # A main account with no free cash cannot block a post-switch entry: the
    # buy is sized and funded off the sleeves ledger.
    _seed(ledgers)
    main_store = ledgers["main"].store
    assert main_store.apply_fill("drain-1", "EEE", "buy", 9_000.0, 10.0, 0.0, strategy_id="main_pipeline")
    later = _after_switch(monkeypatch, 1)
    scores = {"scores": {"graham_value": {"AAA": 0.9, "BBB": -0.5, "CCC": 0.8}}}
    report = _run(ledgers["main"], scores=scores, now=later, output_dir=ledgers["out"],
                  sleeves_broker=ledgers["sleeves"])
    assert report.ran, report.reason
    assert _held(ledgers["sleeves"]).get(SID, {}).get("CCC") == pytest.approx(20.0)


def test_unavailable_sleeves_ledger_blocks_buys_but_sells_run_on_main(ledgers, monkeypatch):
    _seed(ledgers)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", False)
    later = _after_switch(monkeypatch, 1)
    scores = {"scores": {"graham_value": {"AAA": 0.9, "BBB": -0.5, "CCC": 0.8}}}
    n_seed = len(ledgers["main"].submitted)
    report = _run(ledgers["main"], scores=scores, now=later, output_dir=ledgers["out"], sleeves_broker=None)
    assert report.ran, report.reason
    assert report.ledger_mode == slg.MODE_ENTRIES_BLOCKED
    sent = ledgers["main"].submitted[n_seed:]
    assert sent and all(i.side.value == "sell" for i in sent)
    assert _held(ledgers["main"])[SID] == {"AAA": 10.0}
    # CCC (a new top-K name) was not bought anywhere, and the row says why.
    assert "no sleeve entries" in (_row(report).get("skip") or "")
    assert psl.switch_marker(engine=ledgers["main"].store.engine) is None


# ── Exit dust (2026-12-08) ───────────────────────────────────────────────────
# After the switch each sell leg was truncated to 1e-6 (``_qty``). A full exit of
# a held 10.9374989999997 sold 10.937498 and left ~1e-6 behind; a held
# 9.9999999747e-07 (the live CRM dust in module/rsi_extremes) truncated to 0.0,
# so the exit was rejected "Invalid order quantity 0.0" every cycle and the
# position never closed. A closing leg now sells exactly what that ledger holds.


def _seed_on_sleeves(ledgers, monkeypatch, qty):
    """After the switch, the sleeve holds DDD (``qty``) on the sleeves ledger only."""
    later = _after_switch(monkeypatch, 1)
    store = ledgers["sleeves"].store
    assert store.apply_fill("dust-seed-1", "DDD", "buy", qty, QUOTES["DDD"], 0.0, strategy_id=SID)
    return later


@pytest.mark.parametrize("qty", [9.9999999747524271e-07, 10.9374989999997])
def test_full_exit_on_the_sleeves_ledger_leaves_no_dust(ledgers, monkeypatch, qty):
    later = _seed_on_sleeves(ledgers, monkeypatch, qty)
    # DDD is out of the top 2 (a leaver): it must be sold in full.
    scores = {"scores": {"graham_value": {"AAA": 0.9, "BBB": 0.8, "CCC": -0.5, "DDD": -0.9}}}
    report = _run(ledgers["main"], scores=scores, now=later, output_dir=ledgers["out"],
                  sleeves_broker=ledgers["sleeves"])
    assert report.ran, report.reason
    sells = [i for i in ledgers["sleeves"].submitted
             if i.side.value == "sell" and i.strategy_id == SID and i.symbol == "DDD"]
    assert len(sells) == 1
    assert sells[0].qty == pytest.approx(qty, rel=0, abs=1e-12)
    assert sells[0].qty > 0
    assert "DDD" not in _held(ledgers["sleeves"]).get(SID, {})
    ddd = [o for o in _row(report)["orders"] if o["symbol"] == "DDD"]
    assert [o["status"] for o in ddd] != [] and all(o.get("error") is None for o in ddd)
