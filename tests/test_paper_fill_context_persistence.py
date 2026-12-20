"""The paper broker's per-order fill context is stored on the order row.

``.claude/paper_fill_context_persistence_implementation_plan.md``. The broker
measures each paper equity fill's participation cap and square-root impact
(``OrderResult.fill_context``). It is stored as
``paper_orders.fill_context_json`` on the filled row, so the fill-realism readers
(Diagnostics bench ``fill_realism``, Experiments sleeve drawer) can report impact
bps afterwards; ``pilots/fill_impact.py`` aggregates it.
"""
import asyncio
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from data.paper_account_store import PaperAccountStore
from execution import fmp_paper_broker as fpb
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.extended_quotes import ExtQuote
from execution.fmp_paper_broker import FMPPaperBroker
from execution.paper_liquidity import LiquidityInfo
from pilots.fill_impact import NOT_MODELLED_NOTE, parse_fill_context, summarize_fill_impact

_ET = ZoneInfo("America/New_York")
PRE_NOW = datetime(2026, 11, 30, 7, 0, tzinfo=_ET).astimezone(timezone.utc)


@pytest.fixture(autouse=True)
def _no_quote_age_check(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0.0, raising=False)


def _db(tmp_path):
    return "sqlite:///" + str(tmp_path / "paper.db")


def _intent(**kw):
    d = dict(strategy_id="s", symbol="AAPL", side=OrderSide.BUY, qty=100.0,
             order_type=OrderType.MARKET, client_order_id="c1")
    d.update(kw)
    return OrderIntent(**d)


def _liq(adv=None, vol=None):
    return LiquidityInfo(symbol="X", adv_shares=adv, adv_source="daily_bars" if adv else None,
                         daily_vol=vol, market_cap=None, profile_checked=True,
                         notes=[] if adv else ["ADV unknown"])


def _submit(tmp_path, intent, *, price=200.0, liq=None, broker=None):
    b = broker or FMPPaperBroker(db_url=_db(tmp_path))
    row = {"symbol": intent.symbol, "price": price, "marketCap": 3e12}
    with patch("data.fmp_client.quote", return_value=[row]), \
            patch("execution.paper_liquidity.get_liquidity", return_value=liq or _liq(adv=5e7, vol=0.015)):
        return b, asyncio.run(b.submit_order(intent))


def _stored(b_or_store, coid="c1"):
    engine = b_or_store.store.engine if hasattr(b_or_store, "store") else b_or_store.engine
    con = sqlite3.connect(str(engine.url.database))
    try:
        row = con.execute("SELECT fill_context_json, status FROM paper_orders WHERE client_order_id=?",
                          (coid,)).fetchone()
    finally:
        con.close()
    return row


# ---------------------------------------------------------------------------
# Broker -> store
# ---------------------------------------------------------------------------

def test_regular_fill_stores_the_fill_context_it_returned(tmp_path):
    b, r = _submit(tmp_path, _intent())
    assert r.status == OrderStatus.FILLED
    raw, status = _stored(b)
    assert status == "filled"
    stored = json.loads(raw)
    assert stored["impact_bps"] == pytest.approx(r.fill_context["impact_bps"])
    assert stored["impact_bps"] == pytest.approx(0.015 * math.sqrt(100 / 5e7) * 1e4)
    assert stored["adv_shares"] == pytest.approx(5e7) and stored["filled_qty"] == pytest.approx(100.0)
    assert stored["cap_basis"] == r.fill_context["cap_basis"]


def test_partial_fill_stores_its_context(tmp_path):
    b, r = _submit(tmp_path, _intent(qty=15_000.0, symbol="THIN"), price=10.0,
                   liq=_liq(adv=200_000.0, vol=0.04))
    assert r.status == OrderStatus.PARTIALLY_FILLED
    raw, status = _stored(b)
    stored = json.loads(raw)
    assert status == "partially_filled"
    assert stored["filled_qty"] == pytest.approx(10_000.0) and stored["ordered_qty"] == pytest.approx(15_000.0)
    assert stored["impact_bps"] == pytest.approx(0.04 * math.sqrt(0.05) * 1e4)


class _Book:
    def __init__(self, q):
        self.q = q

    def get(self, symbol, *, not_before=None, wait_seconds=None):
        return self.q, None


def test_extended_hours_fill_stores_a_context_with_no_impact(tmp_path, monkeypatch):
    monkeypatch.setattr("execution.fmp_paper_broker._wall_clock_utc", lambda: PRE_NOW)
    monkeypatch.setattr("shared.market_hours.is_us_market_open_now", lambda now: False)
    q = ExtQuote(symbol="AAPL", bid=99.9, ask=100.1, bid_size=100.0, ask_size=1000.0,
                 ts=PRE_NOW - timedelta(seconds=30))
    b = FMPPaperBroker(db_url=_db(tmp_path), quote_book=_Book(q))
    it = _intent(qty=50.0, order_type=OrderType.LIMIT, limit_price=100.2, session="pre")
    with patch("execution.paper_liquidity.get_liquidity", return_value=_liq(adv=1e6, vol=0.02)):
        r = asyncio.run(b.submit_order(it))
    assert r.status == OrderStatus.FILLED
    stored = json.loads(_stored(b)[0])
    assert stored["impact_bps"] is None and "touch" in stored["impact_note"]
    # Recorded, not measured: the aggregate says why instead of reporting 0 bps.
    s = summarize_fill_impact([(json.dumps(stored), 50.0, 100.1)])
    assert s["recorded"] == 1 and s["impact_measured"] == 0 and s["impact_bps_weighted"] is None
    assert "touch" in s["reason"]


def test_a_context_that_cannot_be_serialized_never_blocks_the_fill(tmp_path, monkeypatch):
    # (patch the broker's own helper, not json.dumps, which the store also uses)
    monkeypatch.setattr(fpb, "_json_safe", lambda v: (_ for _ in ()).throw(TypeError("boom")))
    b, r = _submit(tmp_path, _intent())
    assert r.status == OrderStatus.FILLED and r.filled_qty == 100.0
    assert _stored(b) == (None, "filled")


def test_fill_context_json_is_strict_and_drops_non_finite_numbers():
    out = fpb._fill_context_json({"impact_bps": float("nan"), "adv_shares": float("inf"),
                                  "notes": ["a"], "nested": {"x": float("-inf"), "y": 1.5}})
    data = json.loads(out)  # strict JSON: no NaN / Infinity tokens
    assert "NaN" not in out and "Infinity" not in out
    assert data == {"impact_bps": None, "adv_shares": None, "notes": ["a"], "nested": {"x": None, "y": 1.5}}
    assert fpb._fill_context_json(None) is None and fpb._fill_context_json({}) is None


def test_oversized_notes_are_truncated_but_numbers_kept():
    fc = {"impact_bps": 3.0, "notes": ["n" * 500 for _ in range(40)]}
    out = fpb._fill_context_json(fc)
    data = json.loads(out)
    assert len(out) <= fpb._FILL_CONTEXT_MAX_CHARS
    assert data["impact_bps"] == 3.0 and data["notes"][-1] == "(notes truncated)"


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

def _store(tmp_path):
    return PaperAccountStore(_db(tmp_path))


def test_apply_fill_stores_the_context_and_a_retry_keeps_the_first(tmp_path):
    st = _store(tmp_path)
    first = json.dumps({"impact_bps": 1.0})
    assert st.apply_fill("o1", "AAPL", "buy", 1.0, 100.0, strategy_id="s", fill_context_json=first)
    # A retry of a FILLED order is a no-op in the store: the first context stays.
    st.apply_fill("o1", "AAPL", "buy", 1.0, 100.0, strategy_id="s", fill_context_json=json.dumps({"impact_bps": 9.0}))
    assert _stored(st, "o1") == (first, "filled")


def test_apply_fill_without_a_context_stores_null(tmp_path):
    st = _store(tmp_path)
    assert st.apply_fill("o2", "AAPL", "buy", 1.0, 100.0, strategy_id="s")
    assert _stored(st, "o2") == (None, "filled")


def test_a_rejected_fill_carries_no_context(tmp_path):
    st = _store(tmp_path)
    # Far more than the account's cash: the store rejects it.
    ok = st.apply_fill("o3", "AAPL", "buy", 1e9, 100.0, strategy_id="s",
                       fill_context_json=json.dumps({"impact_bps": 1.0}))
    assert ok is False
    row = _stored(st, "o3")
    assert row is None or row[0] is None


def test_migration_adds_every_missing_paper_orders_column(tmp_path):
    """A legacy paper_orders that already has strategy_id but not the columns
    added after it gets each of them (they used to be one try block, so the
    first duplicate-column error skipped the rest)."""
    path = tmp_path / "paper.db"
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("CREATE TABLE paper_orders (client_order_id VARCHAR(100) PRIMARY KEY, "
                    "broker_order_id VARCHAR(100), symbol VARCHAR(64) NOT NULL, side VARCHAR(10) NOT NULL, "
                    "qty FLOAT NOT NULL, target_qty FLOAT, filled_qty FLOAT NOT NULL, filled_avg_price FLOAT, "
                    "status VARCHAR(20) NOT NULL, strategy_id VARCHAR(100), timestamp DATETIME NOT NULL)")
    st = PaperAccountStore(_db(tmp_path))
    with closing(sqlite3.connect(path)) as con, con:
        cols = {r[1] for r in con.execute("PRAGMA table_info(paper_orders)")}
    assert {"pilot_id", "experiment_arm", "leg_group_id", "order_kind", "fill_context_json"} <= cols
    assert st.apply_fill("o1", "AAPL", "buy", 1.0, 100.0, strategy_id="s",
                         fill_context_json=json.dumps({"impact_bps": 2.0}))
    assert json.loads(_stored(st, "o1")[0]) == {"impact_bps": 2.0}


# ---------------------------------------------------------------------------
# Aggregate (pilots/fill_impact.py)
# ---------------------------------------------------------------------------

def _ctx(bps, adv=10_000.0, q=100.0, note=None):
    return json.dumps({"impact_bps": bps, "impact_note": note, "adv_shares": adv, "filled_qty": q})


def test_summary_is_notional_weighted_with_a_median():
    s = summarize_fill_impact([(_ctx(2.0, q=100), 100, 10.0), (_ctx(6.0, q=300), 300, 10.0),
                               (_ctx(10.0, q=100), 100, 0.0)])  # unknown price: median only
    assert s["impact_bps_weighted"] == pytest.approx((2 * 1000 + 6 * 3000) / 4000)
    assert s["impact_bps_median"] == pytest.approx(6.0)
    assert s["impact_measured"] == 3 and s["recorded"] == 3 and s["orders"] == 3
    assert s["adv_participation_median"] == pytest.approx(0.01)
    assert s["adv_participation_max"] == pytest.approx(0.03)
    assert s["reason"] is None


def test_summary_reasons_are_never_a_zero():
    empty = summarize_fill_impact([])
    assert empty["impact_bps_weighted"] is None and empty["reason"] == "no filled orders"

    unrecorded = summarize_fill_impact([(None, 1, 1.0), ("not json", 1, 1.0), ("[1, 2]", 1, 1.0)])
    assert unrecorded["recorded"] == 0 and unrecorded["impact_bps_weighted"] is None
    assert "none of the 3 filled orders recorded a fill context" in unrecorded["reason"]

    unmodelled = summarize_fill_impact([(json.dumps({"adv_shares": 100.0, "filled_qty": 1}), 1, 1.0)])
    assert unmodelled["impact_measured"] == 0 and NOT_MODELLED_NOTE in unmodelled["reason"]
    assert unmodelled["adv_participation_median"] == pytest.approx(0.01)  # ADV still measured

    no_adv = summarize_fill_impact([(_ctx(None, adv=None, note="average daily volume unknown: no impact term"), 1, 1.0)])
    assert "average daily volume unknown" in no_adv["reason"] and no_adv["adv_participation_median"] is None


def test_summary_ignores_negative_nan_and_boolean_bps():
    rows = [(json.dumps({"impact_bps": -1.0, "impact_note": None}), 1, 1.0),
            ('{"impact_bps": NaN, "impact_note": null}', 1, 1.0),
            (json.dumps({"impact_bps": True, "impact_note": None}), 1, 1.0),
            (_ctx(4.0), 100, 10.0)]
    s = summarize_fill_impact(rows)
    assert s["impact_measured"] == 1 and s["impact_bps_weighted"] == pytest.approx(4.0)


def test_summary_measured_but_notional_unknown_says_so():
    s = summarize_fill_impact([(_ctx(3.0, q=None), None, None)])
    assert s["impact_bps_weighted"] is None and s["impact_bps_median"] == pytest.approx(3.0)
    assert "notional is unknown" in s["reason"]


def test_parse_fill_context():
    assert parse_fill_context('{"a": 1}') == {"a": 1}
    for bad in (None, "", "  ", "{", "[]", 3):
        assert parse_fill_context(bad) is None


# ---------------------------------------------------------------------------
# Order list (get_full_orders -> pilots.paper_broker.get_orders -> ``fill``)
# ---------------------------------------------------------------------------

def test_order_list_returns_the_parsed_context_and_nulls_non_finite(tmp_path):
    st = _store(tmp_path)
    st.apply_fill("o1", "AAPL", "buy", 10.0, 100.0, strategy_id="s",
                  fill_context_json='{"impact_bps": 2.5, "impact_note": null, "adv_shares": 1000, '
                                    '"daily_vol": NaN, "filled_qty": 10, "ordered_qty": 10}')
    st.apply_fill("o2", "AAPL", "buy", 1.0, 100.0, strategy_id="s")  # no context recorded
    by_id = {o["order_id"]: o for o in st.get_full_orders()}
    assert by_id["o1"]["fill_context"]["impact_bps"] == 2.5
    assert by_id["o1"]["fill_context"]["daily_vol"] is None  # NaN in storage -> null, strict JSON
    assert by_id["o2"]["fill_context"] is None
    json.dumps(list(by_id.values()), allow_nan=False)


def test_read_only_store_lists_orders_on_a_ledger_without_the_column(tmp_path):
    """The column is deferred: a read-only store on a ledger no writer has
    migrated yet still lists orders (fill_context None) instead of failing on
    'no such column'."""
    path = tmp_path / "paper.db"
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("CREATE TABLE paper_orders (client_order_id VARCHAR(100) PRIMARY KEY, "
                    "broker_order_id VARCHAR(100), symbol VARCHAR(64) NOT NULL, side VARCHAR(10) NOT NULL, "
                    "qty FLOAT NOT NULL, target_qty FLOAT, filled_qty FLOAT NOT NULL, filled_avg_price FLOAT, "
                    "status VARCHAR(20) NOT NULL, strategy_id VARCHAR(100), pilot_id VARCHAR(100), "
                    "experiment_arm VARCHAR(100), leg_group_id VARCHAR(100), order_kind VARCHAR(20), "
                    "timestamp DATETIME NOT NULL)")
        con.execute("INSERT INTO paper_orders VALUES ('o1', 'FMP-o1', 'AAPL', 'buy', 1, NULL, 1, 100, "
                    "'filled', 's', NULL, NULL, NULL, NULL, '2026-11-26 15:00:00')")
    ro = PaperAccountStore(_db(tmp_path), readonly=True)
    orders = ro.get_full_orders()
    assert [o["order_id"] for o in orders] == ["o1"] and orders[0]["fill_context"] is None
    assert len(ro.get_orders()) == 1
    # Once a writer migrates the ledger, the same read-only store sees the column.
    PaperAccountStore(_db(tmp_path)).release()
    assert ro.get_full_orders()[0]["fill_context"] is None  # the old row has none recorded


def test_order_fill_summary():
    from pilots.fill_impact import order_fill_summary

    s = order_fill_summary({"impact_bps": 4.0, "impact_note": None, "adv_shares": 2000.0, "ordered_qty": 15.0,
                            "cap_qty": 10.0, "cap_basis": "adv_participation", "cap_budget": "entry",
                            "liquidity_tier": "small_cap", "notes": ["n1"]}, 10.0)
    assert s == {"impact_bps": 4.0, "impact_reason": None, "adv_participation": pytest.approx(0.005),
                 "adv_shares": 2000.0, "cap_qty": 10.0, "cap_basis": "adv_participation", "cap_budget": "entry",
                 "capped": True, "liquidity_tier": "small_cap", "notes": ["n1"]}
    touch = order_fill_summary({"impact_bps": None, "impact_note": "not charged: fill at the displayed touch"}, 5)
    assert touch["impact_bps"] is None and "touch" in touch["impact_reason"]
    assert touch["adv_participation"] is None and touch["capped"] is None
    assert NOT_MODELLED_NOTE == order_fill_summary({"adv_shares": 10.0}, 1)["impact_reason"]
    assert order_fill_summary(None, 1) is None and order_fill_summary("x", 1) is None


def test_paper_broker_order_list_carries_the_summary(tmp_path, monkeypatch):
    from pilots import paper_broker

    st = _store(tmp_path)
    st.apply_fill("o1", "AAPL", "buy", 10.0, 100.0, strategy_id="s",
                  fill_context_json=json.dumps({"impact_bps": 1.5, "impact_note": None, "adv_shares": 1000.0}))
    st.apply_fill("o2", "MSFT", "buy", 1.0, 100.0, strategy_id="s")
    monkeypatch.setattr(paper_broker, "_read_store", lambda ledger="main": st)
    by_id = {o["order_id"]: o for o in paper_broker.get_orders(limit=10)}
    assert by_id["o1"]["fill"]["impact_bps"] == 1.5
    assert by_id["o1"]["fill"]["adv_participation"] == pytest.approx(0.01)
    assert by_id["o2"]["fill"] is None
    assert all("fill_context" not in o for o in by_id.values())  # raw context stays server-side
    json.dumps(list(by_id.values()), allow_nan=False)
