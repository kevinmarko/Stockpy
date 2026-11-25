"""Tests for pilots/paper_sessions.py: extended-hours session tags on Paper
Broker rows and the GET /pilots/paper-broker/session clock.

A real SQLite PaperAccountStore per test (tmp_path); rows are inserted through
the ORM so each case controls order_kind, timestamps and the JSON blobs exactly.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import event, text

import data.paper_account_store as pas
from data.paper_account_store import (
    PaperAccountStore, PaperClosedTrade, PaperEntrySnapshot, PaperOrder, PaperPosition,
)
from pilots import paper_sessions as ps

# 2026-11-24 is a Tuesday (a normal NYSE trading day). ET = UTC-5 in November.
REGULAR_TS = datetime(2026, 11, 24, 15, 0)   # 10:00 ET
PRE_TS = datetime(2026, 11, 24, 12, 0)       # 07:00 ET
NIGHT_TS = datetime(2026, 11, 25, 3, 0)      # 22:00 ET on 11-24
WEEKEND_TS = datetime(2026, 11, 28, 16, 0)   # Saturday
HALF_DAY_LATE = datetime(2026, 11, 27, 19, 0)  # Fri after Thanksgiving, 14:00 ET (after the 13:00 close)

FULL_QUOTE = {"bid": 100.0, "ask": 100.2, "bid_size": 300, "ask_size": 200,
              "quote_ts": "2026-11-24T12:00:00+00:00", "quote_age_s": 4.5, "spread_bps": 19.98,
              "limit_price": 100.3, "fill_side": "ask", "qty_over_touch_size": 0.05}


@pytest.fixture()
def store(tmp_path):
    ps.clear_cache()
    url = f"sqlite:///{tmp_path / 'paper.db'}"
    writer = PaperAccountStore(db_url=url)
    yield writer
    ps.clear_cache()


def _add(store, *objs):
    with store.Session() as s:
        for o in objs:
            s.add(o)
        s.commit()


def _order(coid, kind=None, ts=REGULAR_TS, symbol="AAPL"):
    return PaperOrder(client_order_id=coid, symbol=symbol, side="buy", qty=1.0, filled_qty=1.0,
                      filled_avg_price=100.0, status="filled", order_kind=kind, timestamp=ts,
                      strategy_id="main_pipeline")


def _snap(sid, coid=None, ki=None, symbol="AAPL"):
    return PaperEntrySnapshot(snapshot_id=sid, symbol=symbol, strategy_id="main_pipeline",
                              entry_ts=REGULAR_TS, entry_price=100.0, side="buy", qty=1.0,
                              client_order_id=coid,
                              key_indicators_json=(json.dumps(ki) if isinstance(ki, dict) else ki))


# ---------------------------------------------------------------------------
# pure rules
# ---------------------------------------------------------------------------

def test_order_session_rules():
    assert ps.order_session("ext_pre", NIGHT_TS) == ("pre", "order_kind")
    assert ps.order_session("ext_post", None) == ("post", "order_kind")
    # NULL order_kind: regular only inside the regular session by the offline clock.
    assert ps.order_session(None, REGULAR_TS) == ("regular", "order_time")
    assert ps.order_session(None, PRE_TS) == (None, None)
    assert ps.order_session(None, NIGHT_TS) == (None, None)
    assert ps.order_session(None, WEEKEND_TS) == (None, None)
    assert ps.order_session(None, HALF_DAY_LATE) == (None, None)
    assert ps.order_session(None, None) == (None, None)
    # The close is exclusive: 16:00:00 ET sharp (21:00 UTC) is not regular; 15:59:59 is.
    assert ps.order_session(None, datetime(2026, 11, 24, 21, 0, 0)) == (None, None)
    assert ps.regular_by_offline_clock(datetime(2026, 11, 24, 21, 0, 0)) is False
    assert ps.regular_by_offline_clock(datetime(2026, 11, 24, 20, 59, 59)) is True
    assert ps.order_session(None, "2026-11-24T15:00:00+00:00") == ("regular", "order_time")
    # Unrecognised kinds are unknown, never "regular".
    assert ps.order_session("ext_overnight", REGULAR_TS) == (None, None)
    assert ps.order_session("weird", REGULAR_TS) == (None, None)


def test_normalize_ext_quote_finite_and_enum_checks():
    q = ps.normalize_ext_quote({"bid": float("nan"), "ask": "inf", "bid_size": "x", "ask_size": True,
                                "spread_bps": "12.5", "fill_side": "mid", "quote_ts": ""})
    assert set(q) == set(ps.QUOTE_FIELDS)
    assert q["bid"] is None and q["ask"] is None and q["bid_size"] is None and q["ask_size"] is None
    assert q["spread_bps"] == 12.5
    assert q["fill_side"] is None and q["quote_ts"] is None and q["limit_price"] is None
    assert ps.normalize_ext_quote(None) is None
    assert ps.normalize_ext_quote({}) is None
    assert ps.normalize_ext_quote("not a dict") is None
    assert ps.normalize_ext_quote(FULL_QUOTE)["fill_side"] == "ask"


def test_normalize_session_enum():
    assert ps.normalize_session("regular") == "regular"
    assert ps.normalize_session("pre") == "pre"
    assert ps.normalize_session("Regular") is None
    assert ps.normalize_session(None) is None


# ---------------------------------------------------------------------------
# enrichment against a real store
# ---------------------------------------------------------------------------

def test_orders_get_session_and_quote_from_snapshot(store):
    _add(store,
         _order("o-pre", "ext_pre", PRE_TS), _order("o-reg", None, REGULAR_TS),
         _order("o-night", None, NIGHT_TS), _order("o-odd", "ext_x", REGULAR_TS),
         _snap("s-pre", "o-pre", {"session": "pre", "ext_quote": FULL_QUOTE}))
    reader = PaperAccountStore(db_url=str(store.engine.url), readonly=True)
    orders = {o["order_id"]: o for o in ps.enrich_orders(reader.get_full_orders(limit=50), reader)}
    assert orders["o-pre"]["session"] == "pre" and orders["o-pre"]["session_source"] == "order_kind"
    assert orders["o-pre"]["ext_quote"]["ask"] == 100.2
    assert orders["o-reg"]["session"] == "regular" and orders["o-reg"]["session_source"] == "order_time"
    assert orders["o-reg"]["ext_quote"] is None
    assert orders["o-night"]["session"] is None and orders["o-night"]["session_source"] is None
    assert orders["o-odd"]["session"] is None
    assert all(o["session_error"] is None for o in orders.values())


def test_entry_session_resolution_order(store):
    _add(store,
         # 1) snapshot tag wins
         _snap("s-tag", "o-tag", {"session": "post", "ext_quote": {"bid": 5, "ask": 5.1}}),
         _order("o-tag", None, REGULAR_TS),
         # 2) PR-2 regular tag (no ext quote)
         _snap("s-regtag", None, {"session": "regular"}),
         # 3) untagged snapshot -> its order's kind
         _snap("s-kind", "o-kind", {"atr_at_entry": 1.2}), _order("o-kind", "ext_post", NIGHT_TS),
         # 4) untagged snapshot -> order with NULL kind inside RTH
         _snap("s-rth", "o-rth", None), _order("o-rth", None, REGULAR_TS),
         # 5) untagged snapshot -> order with NULL kind at night -> unknown
         _snap("s-night", "o-night", "{not json"), _order("o-night", None, NIGHT_TS),
         # 6) untagged snapshot, no order
         _snap("s-lone", "o-missing", {}),
         # 7) bogus tag value
         _snap("s-bad", None, {"session": "overnight"}))
    rows = [{"entry_snapshot_id": sid} for sid in
            ("s-tag", "s-regtag", "s-kind", "s-rth", "s-night", "s-lone", "s-bad", "s-nope", None)]
    out = ps.enrich_closed_trades(rows, store)
    got = [(r["entry_session"], r["entry_session_source"]) for r in out]
    assert got == [
        ("post", "entry_snapshot"), ("regular", "entry_snapshot"), ("post", "entry_order"),
        ("regular", "entry_order"), (None, None), (None, None), (None, None), (None, None), (None, None),
    ]
    assert out[0]["entry_ext_quote"]["bid"] == 5.0 and out[0]["entry_ext_quote"]["bid_size"] is None
    assert out[1]["entry_ext_quote"] is None
    # No exit context on any row: exit unknown, no fallback.
    assert all(r["exit_session"] is None and r["exit_session_source"] is None for r in out)


def test_exit_session_from_exit_context_only(store):
    rows = [
        {"entry_snapshot_id": None,
         "exit_context_json": json.dumps({"exit_session": "post", "ext_quote": {"bid": 9.9, "fill_side": "bid"}})},
        {"entry_snapshot_id": None, "exit_context_json": json.dumps({"exit_session": "regular"})},
        {"entry_snapshot_id": None, "exit_context_json": json.dumps({"reason": "stop"})},
        {"entry_snapshot_id": None, "exit_context_json": "garbage"},
        {"entry_snapshot_id": None, "exit_context_json": None},
    ]
    out = ps.enrich_closed_trades(rows, store)
    assert (out[0]["exit_session"], out[0]["exit_session_source"]) == ("post", "exit_context")
    assert out[0]["exit_ext_quote"]["fill_side"] == "bid"
    assert (out[1]["exit_session"], out[1]["exit_session_source"]) == ("regular", "exit_context")
    assert out[1]["exit_ext_quote"] is None
    for r in out[2:]:
        assert r["exit_session"] is None and r["exit_session_source"] is None and r["exit_ext_quote"] is None


def test_positions_enriched_by_strategy_and_symbol(store):
    _add(store,
         PaperPosition(symbol="AAPL", strategy_id="main_pipeline", qty=2.0, avg_entry_price=100.0,
                       entry_ts=PRE_TS, entry_snapshot_id="s1"),
         PaperPosition(symbol="AAPL", strategy_id="module/x", qty=1.0, avg_entry_price=100.0,
                       entry_ts=REGULAR_TS, entry_snapshot_id=None),
         _snap("s1", "o1", {"session": "pre", "ext_quote": FULL_QUOTE}))
    rows = [{"symbol": "AAPL", "strategy_id": "main_pipeline"}, {"symbol": "aapl", "strategy_id": "module/x"}]
    out = ps.enrich_positions(rows, store)
    assert out[0]["entry_session"] == "pre" and out[0]["entry_ext_quote"]["limit_price"] == 100.3
    assert out[1]["entry_session"] is None and out[1]["entry_session_source"] is None
    assert out[0]["session_error"] is None


class _BrokenStore:
    @property
    def engine(self):
        raise RuntimeError("db gone")


def test_failed_lookup_sets_session_error_never_raises():
    pos = ps.enrich_positions([{"symbol": "A", "strategy_id": "s"}], _BrokenStore())
    assert pos[0]["entry_session"] is None and "db gone" in pos[0]["session_error"]
    trades = ps.enrich_closed_trades(
        [{"entry_snapshot_id": "x", "exit_context_json": json.dumps({"exit_session": "pre"})}], _BrokenStore())
    assert trades[0]["entry_session"] is None and "db gone" in trades[0]["session_error"]
    assert trades[0]["exit_session"] == "pre"  # read from the row itself, unaffected
    orders = ps.enrich_orders([{"order_id": "o", "order_kind": "ext_pre", "created_at": None}], _BrokenStore())
    assert orders[0]["session"] == "pre" and orders[0]["ext_quote"] is None
    assert "db gone" in orders[0]["session_error"]


def test_bulk_reads_use_one_in_query_per_chunk(store, monkeypatch):
    monkeypatch.setattr(ps, "CHUNK_SIZE", 3)
    n = 7
    _add(store, *[_order(f"o{i}", "ext_pre", PRE_TS) for i in range(n)],
         *[_snap(f"s{i}", f"o{i}", {"atr_at_entry": 1}) for i in range(n)])
    statements = []

    def _count(conn, cursor, statement, *args):
        if "IN (" in statement:
            statements.append(statement)

    event.listen(store.engine, "before_cursor_execute", _count)
    try:
        out = ps.enrich_closed_trades([{"entry_snapshot_id": f"s{i}"} for i in range(n)], store)
    finally:
        event.remove(store.engine, "before_cursor_execute", _count)
    assert all(r["entry_session"] == "pre" and r["entry_session_source"] == "entry_order" for r in out)
    # 7 ids / chunk 3 = 3 snapshot queries + 3 order queries; never one per row.
    assert sum("paper_entry_snapshots" in s for s in statements) == 3
    assert sum("paper_orders" in s for s in statements) == 3


def test_readonly_store_without_tables_gives_nulls(tmp_path):
    url = f"sqlite:///{tmp_path / 'empty.db'}"
    import sqlite3
    sqlite3.connect(tmp_path / "empty.db").close()
    reader = PaperAccountStore(db_url=url, readonly=True)
    out = ps.enrich_closed_trades([{"entry_snapshot_id": "s"}], reader)
    assert out[0]["entry_session"] is None and out[0]["session_error"] is None


def test_paper_broker_helpers_wire_enrichment(store, monkeypatch):
    _add(store, _order("o-pre", "ext_pre", PRE_TS),
         _snap("s-pre", "o-pre", {"session": "pre", "ext_quote": FULL_QUOTE}))
    url = str(store.engine.url)
    monkeypatch.setattr(pas, "resolve_database_url", lambda: url)
    from pilots import paper_broker

    orders = paper_broker.get_orders(limit=10)
    assert orders[0]["session"] == "pre" and orders[0]["ext_quote"]["bid"] == 100.0
    assert paper_broker.get_closed_trades(limit=10) == []


# ---------------------------------------------------------------------------
# session clock
# ---------------------------------------------------------------------------

@pytest.fixture()
def decisions_db(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'paper.db'}"
    writer = PaperAccountStore(db_url=url)
    monkeypatch.setattr(pas, "resolve_database_url", lambda: url)
    ps.clear_cache()
    yield writer
    ps.clear_cache()


def _decisions_table(store, with_session=True):
    cols = ("id INTEGER PRIMARY KEY, trading_date VARCHAR(10), reason VARCHAR(96), outcome VARCHAR(16), "
            "symbol VARCHAR(16), strategy_id VARCHAR(100)")
    if with_session:
        cols += ", session VARCHAR(16)"
    with store.engine.begin() as conn:
        conn.execute(text(f"CREATE TABLE entry_decisions ({cols})"))
        # 4 spread rows over 2 symbols (two cycles each), 2 stale rows for one symbol,
        # plus rows that must not count (other strategy, other day, non-ext reasons).
        rows = [("2026-11-24", "ext_spread_too_wide", sym, "main_pipeline")
                for sym in ("AAPL", "AAPL", "MSFT", "MSFT")]
        rows += [("2026-11-24", "ext_stale_quote", "AAPL", None)] * 2
        rows += [("2026-11-24", "extended_other", "AAPL", "main_pipeline"),
                 ("2026-11-24", "submitted", "AAPL", "main_pipeline"),
                 ("2026-11-23", "ext_stale_quote", "AAPL", "main_pipeline"),
                 ("2026-11-24", "ext_spread_too_wide", "NVDA", "rulearm/s3/a"),
                 ("2026-11-24", "ext_spread_too_wide", "TSLA", "module/momentum")]
        for day, reason, sym, strat in rows:
            conn.execute(text("INSERT INTO entry_decisions (trading_date, reason, outcome, symbol, strategy_id) "
                              "VALUES (:d, :r, 'skipped', :s, :st)"),
                         {"d": day, "r": reason, "s": sym, "st": strat})


def test_session_status_pre(decisions_db):
    _decisions_table(decisions_db)
    out = ps.compute_session_status(datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc))
    assert out["state"] == "pre" and out["session"] == "pre"
    assert out["clock_source"] == "offline_calendar"
    assert out["window_start"] == "2026-11-24T09:00:00+00:00"
    assert out["window_end"] == "2026-11-24T14:30:00+00:00"
    # "extended_other" does not start with "ext_"; other days are not counted.
    # Sleeve / rule-arm rows are excluded; count = decision rows, symbols = distinct names.
    assert out["ext_skips_today"] == [{"reason": "ext_spread_too_wide", "count": 4, "symbols": 2},
                                      {"reason": "ext_stale_quote", "count": 2, "symbols": 1}]
    assert out["ext_skips_error"] is None
    assert "main_pipeline" in out["ext_skips_scope"]
    from settings import settings
    assert out["settings"]["max_spread_bps"] == float(settings.PAPER_EXT_MAX_SPREAD_BPS)


def test_session_status_regular_post_closed(decisions_db):
    _decisions_table(decisions_db)
    reg = ps.compute_session_status(datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc))
    assert reg["state"] == "regular" and reg["window_start"] is None
    post = ps.compute_session_status(datetime(2026, 11, 24, 22, 0, tzinfo=timezone.utc))
    assert post["state"] == "post" and post["window_end"] == "2026-11-25T01:00:00+00:00"
    night = ps.compute_session_status(datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc))
    assert night["state"] == "closed" and night["session"] is None and night["reason"]
    weekend = ps.compute_session_status(datetime(2026, 11, 28, 16, 0, tzinfo=timezone.utc))
    assert weekend["state"] == "closed" and "not an NYSE trading day" in weekend["reason"]
    assert weekend["ext_skips_today"] == []


def test_session_status_never_calls_fmp(decisions_db, monkeypatch):
    from shared import market_hours as mh

    def _boom(*_a, **_k):
        raise AssertionError("the session endpoint must not read the FMP market-open clock")

    monkeypatch.setattr(mh, "is_us_market_open_now", _boom)
    out = ps.compute_session_status(datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc))
    assert out["state"] == "regular"


def test_session_status_unknown_calendar(decisions_db, monkeypatch):
    from shared import market_hours as mh

    monkeypatch.setattr(mh, "is_nyse_trading_day", lambda d: None)
    out = ps.compute_session_status(datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc))
    assert out["state"] == "unknown" and out["session"] is None and "calendar" in out["reason"]


def test_session_status_clock_raises_is_unknown(decisions_db, monkeypatch):
    from shared import market_hours as mh

    def _raise(*_a, **_k):
        raise RuntimeError("clock broke")

    monkeypatch.setattr(mh, "paper_session", _raise)
    out = ps.compute_session_status(datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc))
    assert out["state"] == "unknown" and "clock broke" in out["reason"]


def test_ext_skips_missing_table_or_session_column(decisions_db):
    out = ps.compute_session_status(datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc))
    assert out["ext_skips_today"] is None and "not found" in out["ext_skips_error"]
    ps.clear_cache()
    _decisions_table(decisions_db, with_session=False)
    out = ps.compute_session_status(datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc))
    assert out["ext_skips_today"] is None and "session column" in out["ext_skips_error"]


def test_session_status_wall_clock_is_cached(decisions_db, monkeypatch):
    calls = []
    real = ps._build_status

    def _spy(now):
        calls.append(now)
        return real(now)

    monkeypatch.setattr(ps, "_build_status", _spy)
    a = ps.compute_session_status()
    b = ps.compute_session_status()
    assert len(calls) == 1 and a == b
    b["state"] = "mutated"
    assert ps.compute_session_status()["state"] != "mutated"  # callers get copies


def test_session_endpoint_shape(decisions_db, monkeypatch):
    from fastapi.testclient import TestClient

    import api.pilots_api as pilots_api
    from settings import settings

    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    resp = TestClient(pilots_api.app, client=("127.0.0.1", 54123)).get("/pilots/paper-broker/session")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"generated_at", "state", "session", "window_start", "window_end", "reason",
                         "clock_source", "settings", "ext_skips_today", "ext_skips_error", "ext_skips_scope"}
    assert body["state"] in ("pre", "regular", "post", "closed", "unknown")
    assert set(body["settings"]) == {"max_spread_bps", "limit_buffer_bps", "max_quote_age_seconds",
                                      "exit_limit_buffer_bps"}


def test_session_endpoint_never_500(monkeypatch):
    from fastapi.testclient import TestClient

    import api.pilots_api as pilots_api
    from settings import settings

    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)

    def _raise(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(ps, "compute_session_status", _raise)
    resp = TestClient(pilots_api.app, client=("127.0.0.1", 54123)).get("/pilots/paper-broker/session")
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "unknown" and "boom" in body["reason"] and body["ext_skips_today"] is None


def test_orders_and_closed_limits_are_clamped(monkeypatch):
    from fastapi.testclient import TestClient

    import api.pilots_api as pilots_api
    from settings import settings

    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    c = TestClient(pilots_api.app, client=("127.0.0.1", 54123))
    assert c.get("/pilots/paper-broker/orders?limit=100000").status_code == 422
    assert c.get("/pilots/paper-broker/closed-trades?limit=0").status_code == 422


def test_paper_broker_settings_groups():
    import api.pilots_api as pilots_api
    from shared.env_io import ALLOWED_KEYS

    groups = dict(pilots_api._PAPER_BROKER_GROUPS)
    ext = {k: extras for k, _kind, extras in groups["Extended-hours paper fills"]}
    assert ext == {
        "PAPER_EXT_MAX_SPREAD_BPS": {"min": 0.5, "max": 1000.0, "step": 5.0},
        "PAPER_EXT_LIMIT_BUFFER_BPS": {"min": 0.0, "max": 500.0, "step": 1.0},
        "PAPER_EXT_MAX_QUOTE_AGE_SECONDS": {"min": 1.0, "max": 3600.0, "step": 10.0},
        "PAPER_EXT_EXIT_LIMIT_BUFFER_BPS": {"min": 0.0, "max": 500.0, "step": 5.0},
    }
    sleeves = [k for k, _kind, _e in groups["Sleeve budgets"]]
    assert sleeves == ["FORWARD_TEST_SLEEVE_CASH", "MODULE_SLEEVE_CASH", "RULE_ARM_SLEEVE_CASH"]
    for k in list(ext) + sleeves:
        assert k in ALLOWED_KEYS


def test_ext_skips_without_strategy_column_still_counts(decisions_db):
    with decisions_db.engine.begin() as conn:
        conn.execute(text("CREATE TABLE entry_decisions (id INTEGER PRIMARY KEY, trading_date VARCHAR(10), "
                          "reason VARCHAR(96), symbol VARCHAR(16), session VARCHAR(16))"))
        conn.execute(text("INSERT INTO entry_decisions (trading_date, reason, symbol) "
                          "VALUES ('2026-11-24', 'ext_stale_quote', 'AAPL')"))
    out = ps.compute_session_status(datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc))
    assert out["ext_skips_today"] == [{"reason": "ext_stale_quote", "count": 1, "symbols": 1}]


def test_skips_cache_miss_uses_the_shared_engine_and_leaves_it_open(decisions_db):
    """A skips-cache miss reads through the shared read-only engine, so there
    is no per-miss engine to build or dispose."""
    import data.paper_account_store as pas

    _decisions_table(decisions_db)
    pas.reset_shared_readonly_engines()
    out = ps.compute_session_status(datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc))
    assert out["ext_skips_today"]
    engines = list(pas._SHARED_READONLY_ENGINES.values())
    assert len(engines) == 1
    with engines[0].connect() as conn:  # still open for the next reader
        conn.exec_driver_sql("SELECT 1")


def test_settings_block_has_exit_limit_buffer(monkeypatch):
    import types

    import settings as settings_mod
    # The field does not exist on main (pydantic refuses setattr): swap in a namespace.
    monkeypatch.setattr(settings_mod, "settings", types.SimpleNamespace(PAPER_EXT_EXIT_LIMIT_BUFFER_BPS=50.0))
    assert ps._settings_block()["exit_limit_buffer_bps"] == 50.0
    monkeypatch.setattr(settings_mod, "settings",
                        types.SimpleNamespace(PAPER_EXT_EXIT_LIMIT_BUFFER_BPS=float("nan")))
    assert ps._settings_block()["exit_limit_buffer_bps"] is None
    assert ps.session_status_fallback(RuntimeError("x"))["settings"]["exit_limit_buffer_bps"] is None


def test_given_snapshot_ids_skip_the_positions_requery(store, monkeypatch):
    _add(store, PaperPosition(symbol="AAPL", strategy_id="main_pipeline", qty=2.0, avg_entry_price=100.0,
                              entry_ts=PRE_TS, entry_snapshot_id="s1"),
         _snap("s1", "o1", {"session": "pre", "ext_quote": FULL_QUOTE}))

    def _boom(*a, **k):
        raise AssertionError("must not re-read paper_positions")

    monkeypatch.setattr(ps, "_open_position_snapshot_ids", _boom)
    out = ps.enrich_positions([{"symbol": "AAPL", "strategy_id": "main_pipeline"}], store,
                              snapshot_ids={("main_pipeline", "AAPL"): "s1"})
    assert out[0]["entry_session"] == "pre" and out[0]["session_error"] is None
    # an empty map is "given": positions without a snapshot stay null, still no re-read
    out = ps.enrich_positions([{"symbol": "AAPL", "strategy_id": "main_pipeline"}], store, snapshot_ids={})
    assert out[0]["entry_session"] is None and out[0]["session_error"] is None
