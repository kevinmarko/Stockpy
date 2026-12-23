"""Paper position quotes fetched beside forecasting (pipeline/production_steps.py
``_start_paper_mark_prewarm``): StrategyEvalStep's account marking then finds
them in the cycle's quote reuse window instead of waiting ~29 s for them
(docs/FMP_INTEGRATION.md section 32)."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pandas as pd
import pytest

import data.paper_account_store as pas
from data.market_data import FMPProvider, current_quote_reuse_seconds, cycle_quote_reuse
from data.paper_account_store import PaperAccountStore, PaperPosition
from db_config import session_scope
from pipeline import production_steps as ps
from settings import settings


def _ctx(**extras):
    return SimpleNamespace(context_extras=dict(extras))


@pytest.fixture
def held():
    """Positions in the per-test temp ledger (root conftest isolation)."""
    store = PaperAccountStore()
    with session_scope(store.Session) as s:
        for sym, sid, qty in [("BBB", "main_pipeline", 2.0), ("AAA", "manual", 3.0),
                              ("AAA", "main_pipeline", 1.0), ("CCC", "main_pipeline", 0.0),
                              ("SPY 2027-01-15 $500 CALL", "manual", 1.0)]:
            s.add(PaperPosition(symbol=sym, strategy_id=sid, qty=qty, avg_entry_price=10.0))
    return store


@pytest.fixture
def fetched(monkeypatch):
    calls = []
    monkeypatch.setattr(pas, "_fetch_stock_prices",
                        lambda symbols: calls.append((list(symbols), current_quote_reuse_seconds())) or {})
    return calls


def test_fetches_every_symbol_marking_will_ask_for_inside_the_reuse_window(held, fetched):
    with cycle_quote_reuse(480):
        ps._start_paper_mark_prewarm(_ctx()).join(5)
        held.get_account()
    assert fetched[0] == (["AAA", "BBB", "SPY"], 480.0)
    assert fetched[1] == fetched[0]  # marking asks for exactly the same set


def test_not_started_where_the_quotes_could_not_be_reused(held, fetched):
    assert ps._start_paper_mark_prewarm(_ctx()) is None  # outside a cycle
    with cycle_quote_reuse(0):
        assert ps._start_paper_mark_prewarm(_ctx()) is None
    assert fetched == []


@pytest.mark.parametrize("extras", [{"data_is_synthetic": True}, {ps._RULE_STUDY_OBSERVE_PASS_KEY: True}])
def test_not_started_on_synthetic_or_observe_passes(held, fetched, extras):
    with cycle_quote_reuse(480):
        assert ps._start_paper_mark_prewarm(_ctx(**extras)) is None
    assert fetched == []


def test_nothing_held_starts_nothing(fetched):
    PaperAccountStore()
    with cycle_quote_reuse(480):
        assert ps._start_paper_mark_prewarm(_ctx()) is None


def test_an_unreadable_ledger_never_raises(monkeypatch, fetched):
    monkeypatch.setattr(pas.PaperAccountStore, "marking_symbols",
                        lambda self: (_ for _ in ()).throw(RuntimeError("locked")))
    with cycle_quote_reuse(480):
        assert ps._start_paper_mark_prewarm(_ctx()) is None


def test_does_not_wait_for_the_fetch(held, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(pas, "_fetch_stock_prices", lambda symbols: release.wait(10) and {})
    with cycle_quote_reuse(480):
        thread = ps._start_paper_mark_prewarm(_ctx())
    assert thread.is_alive()
    release.set()
    thread.join(5)
    assert not thread.is_alive()


def test_the_forecasting_step_starts_it(monkeypatch):
    seen = []
    monkeypatch.setattr(ps, "_start_paper_mark_prewarm", seen.append)
    engine = SimpleNamespace(forecasting_engine=SimpleNamespace())
    ctx = SimpleNamespace(progress=None, dashboard_df=pd.DataFrame({"Symbol": [], "Price": []}),
                          engine_context=engine, tech_raw={}, context_extras={})
    try:
        ps.ForecastingStep().run(ctx)
    except Exception:  # noqa: BLE001 -- only the start is under test; the fake engine forecasts nothing
        pass
    assert seen == [ctx]


@pytest.mark.real_paper_marking
@pytest.mark.parametrize("wait_for_prewarm", [True, False])
def test_each_symbol_is_asked_once_and_equity_uses_the_quote(monkeypatch, wait_for_prewarm):
    """Through the real price provider and FMPProvider, finished or still in flight."""
    store = PaperAccountStore()
    with session_scope(store.Session) as s:
        for sym in ("AAA", "BBB"):
            s.add(PaperPosition(symbol=sym, strategy_id="main_pipeline", qty=1.0, avg_entry_price=10.0))
    asked = []

    def _quote(symbol):
        asked.append(symbol)
        time.sleep(0.2)
        return [{"symbol": symbol, "price": 50.0, "timestamp": int(time.time())}]

    monkeypatch.setattr("data.fmp_client.quote", _quote)
    fmp = FMPProvider(api_key="test-key-abc123")
    monkeypatch.setattr("data.market_data.get_provider",
                        lambda: SimpleNamespace(get_quotes_batch=fmp._quotes_one_by_one))
    with cycle_quote_reuse(480):
        thread = ps._start_paper_mark_prewarm(_ctx())
        if wait_for_prewarm:
            thread.join(10)
        equity = ps._paper_account_equity()
        thread.join(10)
    assert sorted(asked) == ["AAA", "BBB"]
    assert equity == pytest.approx(float(settings.FMP_PAPER_STARTING_CASH) + 100.0)
