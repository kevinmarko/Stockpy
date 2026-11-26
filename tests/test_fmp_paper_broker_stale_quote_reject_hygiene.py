"""tests/test_fmp_paper_broker_stale_quote_reject_hygiene.py

Stale-quote reject hygiene on paper (logging and telemetry only):

* the first stale-quote reject per (symbol, side) in an ET session logs at
  ERROR, every repeat at INFO with the running count (2026-11-21..25: one stuck
  ``sell CRAC`` logged 8 ERRORs);
* the order outcome is unchanged (still REJECTED every time);
* ``execution/stale_quote_rejects.py`` is thread-safe, bounded and keyed by
  the ET session date;
* ``state_snapshot.json`` carries ``paper_stuck_exits``: open main_pipeline
  positions whose SELL was rejected for a stale quote this session.

Write-up: docs/known_issues/paper_stale_quote_reject_log_spam_2026_11.md.
"""
import asyncio
import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from execution import stale_quote_rejects as sqr
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.fmp_paper_broker import FMPPaperBroker
from execution.kill_switch import GlobalKillSwitch
from execution.order_manager import OrderManager

# 2026-11-24 15:00 UTC = 10:00 ET; 2026-11-25 15:00 UTC is the next ET session.
_DAY1 = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
_DAY1_LATE = datetime(2026, 11, 25, 4, 30, tzinfo=timezone.utc)  # 23:30 ET, still 11-24
_DAY2 = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clean_tally(monkeypatch):
    sqr.reset()
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0, raising=False)
    monkeypatch.setattr(
        "settings.settings.PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", False, raising=False
    )
    yield
    sqr.reset()


def _db_url() -> str:
    return "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="sqr_"), "paper.db")


def _intent(coid, side=OrderSide.SELL, symbol="CRAC", strategy_id="main_pipeline"):
    return OrderIntent(
        strategy_id=strategy_id, symbol=symbol, side=side, qty=5.0,
        order_type=OrderType.MARKET, client_order_id=coid,
    )


def _stale_quote(symbol="CRAC", age=4 * 3600):
    return [{"symbol": symbol, "price": 10.0, "timestamp": time.time() - age}]


def _not_accepted_records(caplog):
    return [r for r in caplog.records if r.getMessage().startswith("Order not accepted")]


# ── Logging: ERROR once per session, INFO with a count after ────────────────


def test_repeated_stale_sell_logs_error_once_then_info_with_count(tmp_path, caplog):
    broker = FMPPaperBroker(db_url=_db_url())
    manager = OrderManager(broker, kill_switch=GlobalKillSwitch(sentinel_file=tmp_path / "KS"))
    caplog.set_level(logging.INFO)
    results = []
    with patch("data.fmp_client.quote", return_value=_stale_quote()):
        for i in range(3):
            results.append(asyncio.run(manager.submit_order_with_idempotency(_intent(f"c{i}"))))

    # Outcome unchanged: every attempt is still rejected for the stale quote.
    assert [r.status for r in results] == [OrderStatus.REJECTED] * 3
    assert all(r.error_message.startswith("Stale quote") for r in results)

    recs = _not_accepted_records(caplog)
    assert [r.levelno for r in recs] == [logging.ERROR, logging.INFO, logging.INFO]
    assert "#2 this session" in recs[1].getMessage()
    assert "#3 this session" in recs[2].getMessage()
    assert sqr.count("CRAC", OrderSide.SELL) == 3


def test_other_side_and_other_symbol_each_get_their_own_first_error(tmp_path, caplog):
    broker = FMPPaperBroker(db_url=_db_url())
    manager = OrderManager(broker, kill_switch=GlobalKillSwitch(sentinel_file=tmp_path / "KS"))
    caplog.set_level(logging.INFO)
    with patch("data.fmp_client.quote", side_effect=lambda s: _stale_quote(s)):
        asyncio.run(manager.submit_order_with_idempotency(_intent("a", OrderSide.SELL, "CRAC")))
        asyncio.run(manager.submit_order_with_idempotency(_intent("b", OrderSide.BUY, "CRAC")))
        asyncio.run(manager.submit_order_with_idempotency(_intent("c", OrderSide.BUY, "NTDOY")))
    assert [r.levelno for r in _not_accepted_records(caplog)] == [logging.ERROR] * 3


def test_non_stale_rejects_are_never_downgraded(tmp_path, caplog):
    broker = FMPPaperBroker(db_url=_db_url())
    manager = OrderManager(
        broker, kill_switch=GlobalKillSwitch(sentinel_file=tmp_path / "KS"), max_retries=0
    )
    caplog.set_level(logging.INFO)
    with patch("data.fmp_client.quote", return_value=[]):  # quote not found -> ERROR result
        for i in range(2):
            asyncio.run(manager.submit_order_with_idempotency(_intent(f"n{i}")))
    recs = _not_accepted_records(caplog)
    assert recs and all(r.levelno == logging.ERROR for r in recs)


# ── The tally itself ────────────────────────────────────────────────────────


def test_new_et_session_starts_the_count_over():
    assert sqr.record("CRAC", "sell", quote_age_seconds=1.0, reason="r", now_utc=_DAY1) == 1
    # 23:30 ET is still the 11-24 session even though the UTC date is 11-25.
    assert sqr.record("CRAC", "sell", quote_age_seconds=1.0, reason="r", now_utc=_DAY1_LATE) == 2
    assert sqr.record("CRAC", "sell", quote_age_seconds=1.0, reason="r", now_utc=_DAY2) == 1
    # The previous session's entries are dropped, not kept forever.
    assert len(sqr._REJECTS) == 1


def test_record_is_thread_safe():
    def work():
        for _ in range(200):
            sqr.record("CRAC", OrderSide.SELL, quote_age_seconds=5.0, reason="r", now_utc=_DAY1)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sqr.count("CRAC", "sell", now_utc=_DAY1) == 1600


def test_tally_is_bounded(monkeypatch):
    monkeypatch.setattr(sqr, "_MAX_ENTRIES", 3)
    for sym in ("A", "B", "C"):
        assert sqr.record(sym, "sell", quote_age_seconds=1.0, reason="r", now_utc=_DAY1) == 1
    # Past the cap a new key is not tracked (0 = not recorded, so it still logs at ERROR).
    assert sqr.record("D", "sell", quote_age_seconds=1.0, reason="r", now_utc=_DAY1) == 0
    assert len(sqr._REJECTS) == 3
    # Existing keys keep counting.
    assert sqr.record("A", "sell", quote_age_seconds=1.0, reason="r", now_utc=_DAY1) == 2


def test_unknown_quote_age_is_none_never_a_made_up_number():
    sqr.record("CRAC", "sell", quote_age_seconds=None, reason="quote has no timestamp", now_utc=_DAY1)
    sqr.record("ET", "sell", quote_age_seconds=float("nan"), reason="x", now_utc=_DAY1)
    ages = {r["symbol"]: r["quote_age_seconds"] for r in sqr.session_rejects(now_utc=_DAY1)}
    assert ages == {"CRAC": None, "ET": None}


def test_broker_records_the_measured_quote_age():
    broker = FMPPaperBroker(db_url=_db_url())
    with patch("data.fmp_client.quote", return_value=_stale_quote(age=5 * 3600)):
        asyncio.run(broker.submit_order(_intent("q1")))
    (row,) = sqr.session_rejects()
    assert row["symbol"] == "CRAC" and row["side"] == "sell" and row["reject_count"] == 1
    assert row["quote_age_seconds"] == pytest.approx(5 * 3600, abs=60)
    assert row["strategies"] == ["main_pipeline"]


def test_stuck_exits_filters_to_held_main_pipeline_sells():
    sqr.record("CRAC", "sell", quote_age_seconds=13000.0, reason="r", strategy_id="main_pipeline", now_utc=_DAY1)
    sqr.record("CRAC", "sell", quote_age_seconds=18700.0, reason="r2", strategy_id="main_pipeline", now_utc=_DAY1)
    sqr.record("NTDOY", "buy", quote_age_seconds=950.0, reason="r", strategy_id="main_pipeline", now_utc=_DAY1)
    sqr.record("SOLD", "sell", quote_age_seconds=1000.0, reason="r", strategy_id="main_pipeline", now_utc=_DAY1)
    sqr.record("SLV", "sell", quote_age_seconds=1000.0, reason="r", strategy_id="module/x", now_utc=_DAY1)
    out = sqr.stuck_exits(["crac", "NTDOY", "SLV"], now_utc=_DAY1)
    assert out == [{
        "symbol": "CRAC", "reject_count": 2, "quote_age_seconds": 18700.0, "reason": "r2", "kind": "stale_quote",
        "first_rejected_at": _DAY1.isoformat(), "last_rejected_at": _DAY1.isoformat(),
    }]


# ── state_snapshot.json: paper_stuck_exits ─────────────────────────────────


def _write_snapshot(tmp_path, monkeypatch):
    import main_orchestrator as mo
    from settings import settings

    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'r.db'}")
    df = pd.DataFrame([{"Symbol": "CRAC", "Action Signal": "SELL", "Price": 1.0}])
    mo._write_state_snapshot({}, df, ["CRAC"])
    return json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))


def test_snapshot_lists_stuck_exits(tmp_path, monkeypatch):
    sqr.record("CRAC", "sell", quote_age_seconds=13320.0, reason="quote is 13320s old (max 900s)",
               strategy_id="main_pipeline")
    monkeypatch.setattr(
        "data.paper_account_store.PaperAccountStore.open_positions_by_strategy",
        lambda self, ids: {"main_pipeline": [{"symbol": "CRAC", "qty": 5.0, "avg_entry_price": 9.0}]},
    )
    snap = _write_snapshot(tmp_path, monkeypatch)
    (row,) = snap["paper_stuck_exits"]
    assert row["symbol"] == "CRAC" and row["reject_count"] == 1
    assert row["quote_age_seconds"] == 13320.0


def test_snapshot_empty_list_when_nothing_stuck(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "data.paper_account_store.PaperAccountStore.open_positions_by_strategy",
        lambda self, ids: {},
    )
    assert _write_snapshot(tmp_path, monkeypatch)["paper_stuck_exits"] == []


def test_snapshot_null_when_positions_unreadable(tmp_path, monkeypatch):
    sqr.record("CRAC", "sell", quote_age_seconds=1.0, reason="r", strategy_id="main_pipeline")

    def boom(self, ids):
        raise RuntimeError("db locked")

    monkeypatch.setattr(
        "data.paper_account_store.PaperAccountStore.open_positions_by_strategy", boom
    )
    snap = _write_snapshot(tmp_path, monkeypatch)
    assert "paper_stuck_exits" in snap and snap["paper_stuck_exits"] is None
