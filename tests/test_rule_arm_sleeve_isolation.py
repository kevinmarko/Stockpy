"""tests/test_rule_arm_sleeve_isolation.py

End-to-end isolation of the S3 rule-arm paper sleeves
(``execution/rule_arm_sleeves.py::run_rule_arm_sleeves``). One real runner
drive: a sleeve BUY fills, a later SELL signal closes it into a real
``paper_closed_trades`` row with ``strategy_id == rulearm/s3_entry_rules/<arm>``.
That row must then stay invisible to everything main_pipeline owns:

* the feature-freeze count of pipeline-owned closed trades;
* the ``transactions_store`` trades ledger (production Kelly's input);
* main_pipeline's open-position set and its ``RiskContext`` positions;
* the order tags: ``experiment_arm`` ``s3_entry_rules:<arm>``, never
  ``strategy_id == main_pipeline``.

Fixtures and helpers come from ``tests/test_rule_arm_sleeves.py``; the root
conftest redirects the DBs and OUTPUT_DIR, and the broker here is a fake over a
temp-file paper store, so the live DB is never touched.
"""
from __future__ import annotations

import asyncio

import pytest

from execution.module_sleeve_ids import is_paper_sleeve_strategy
from execution.rule_arm_ids import experiment_arm_tag, is_rule_arm_strategy
from scripts.feature_freeze_status import pipeline_owned
from settings import settings

# Reuse the sibling file's fixtures (pytest resolves them by name) and helpers.
from tests.test_rule_arm_sleeves import (  # noqa: F401
    LATER, LIVE_TAKEN, PRICES, RUN_ARMS, STUDY,
    _FakeBroker, _at, _closed, _hold_rows, _held, _row, _run, _seed, paper_env, sid, wall,
)

PIPELINE_ID = "main_pipeline"


@pytest.fixture
def closed_sleeve(paper_env, monkeypatch, wall):
    """Seed the sleeves (BUYs), then close AAA with a SELL-signal row at a profit.

    Returns ``(broker, report)``; the broker's store holds the closed rulearm
    rows plus a ``main_pipeline`` ZZZ position seeded beside them."""
    monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True, raising=False)
    broker = _FakeBroker(PRICES)
    _seed(broker)
    assert broker.store.apply_fill(client_order_id="mp-1", symbol="ZZZ", side="buy", qty=3.0,
                                   fill_price=10.0, strategy_id=PIPELINE_ID)
    _at(monkeypatch, wall, LATER)
    prices = dict(PRICES, AAA=55.0)
    broker.quotes = prices
    rows = _hold_rows(prices, AAA=_row("AAA", 55.0, signal="SELL"))
    report = _run(broker, now=LATER, rows=rows, payload=None)
    return broker, report


def test_sell_closes_the_sleeve_into_a_rulearm_closed_trade(closed_sleeve):
    broker, report = closed_sleeve
    sleeve_a = next(s for s in report.sleeves if s["strategy_id"] == sid("A"))
    assert {e["symbol"]: e["close_reason"] for e in sleeve_a["exits"]}["AAA"] == "signal_sell"
    trade = _closed(broker, sid("A"))["AAA"]
    assert trade["strategy_id"] == f"rulearm/{STUDY}/A"
    assert trade["close_reason"] == "signal_sell"
    # Every closed row in the ledger is a rulearm row, never main_pipeline.
    closed = broker.store.get_full_closed_trades()
    assert closed and all(is_rule_arm_strategy(t["strategy_id"]) for t in closed)
    assert "AAA" not in _held(broker)[sid("A")]


def test_freeze_count_excludes_the_sleeve_trade(closed_sleeve):
    broker, _ = closed_sleeve
    closed = broker.store.get_full_closed_trades()
    assert any(t["strategy_id"] == sid("A") for t in closed)
    counted, excluded = pipeline_owned(closed)
    assert counted == [] and excluded == []
    # The store's own per-strategy counter agrees.
    assert broker.store.count_closed_trades(PIPELINE_ID) == 0
    assert broker.store.count_closed_trades(sid("A")) == 1


def test_nothing_reaches_the_transactions_ledger(closed_sleeve):
    from data.paper_account_store import PaperAccountStore

    broker, _ = closed_sleeve
    store = broker.store
    sleeve_trades = [t for t in store.get_full_closed_trades() if t["strategy_id"] == sid("A")]
    assert sleeve_trades
    for t in sleeve_trades:
        assert t.get("bridge_status") != "bridged"

    class _Pos:
        strategy_id = sid("A")
        symbol = "AAA"

    reason = PaperAccountStore._bridge_exclusion_reason(_Pos())
    assert reason and "rule-arm" in reason
    # Bridge was enabled, yet the Kelly ledger holds no trade at all.
    assert store._transactions_store is not None
    assert store._transactions_store.closed_trades_df().empty


def test_main_pipeline_book_and_risk_context_exclude_the_sleeve(closed_sleeve):
    broker, _ = closed_sleeve
    # Sleeve positions are still open next to main_pipeline's ZZZ.
    open_pos = asyncio.run(broker.get_open_positions())
    assert {p.strategy_id for p in open_pos} >= {PIPELINE_ID, sid("A")}
    # The same filters main_orchestrator applies to build main_pipeline's
    # own positions (`own_pos`) and RiskContext.open_positions.
    risk_positions = [p for p in open_pos if not is_paper_sleeve_strategy(p.strategy_id)]
    own_pos = [p for p in open_pos if p.strategy_id == PIPELINE_ID]
    assert {p.symbol for p in risk_positions} == {"ZZZ"}
    assert {p.symbol for p in own_pos} == {"ZZZ"}
    assert broker.store.open_position_symbols(PIPELINE_ID) == {"ZZZ"}
    assert broker.store.open_position_symbols(sid("A")) == LIVE_TAKEN - {"AAA"}


def test_every_order_is_tagged_with_the_arm_and_never_main_pipeline(closed_sleeve):
    broker, _ = closed_sleeve
    sides = {i.side.value for i in broker.submitted}
    assert {"buy", "sell"} <= sides
    for intent in broker.submitted:
        arm = intent.strategy_id[-1]
        assert intent.strategy_id == f"rulearm/{STUDY}/{arm}" and arm in RUN_ARMS
        assert intent.strategy_id != PIPELINE_ID
        assert intent.experiment_arm == experiment_arm_tag(STUDY, arm) == f"s3_entry_rules:{arm}"
    # The seeded ZZZ fill went straight to the store, never through the sleeve runner.
    assert not any(i.symbol == "ZZZ" for i in broker.submitted)
