"""Tests for pilots/paper_portfolio.py (Paper Broker portfolio workbench) and
its two GET endpoints.

Positions and closed trades are seeded straight into the root conftest's
per-test paper DB (``_isolate_paper_and_transactions_db_in_tests``); marks
come from patching ``data.paper_account_store._fetch_stock_prices`` (the
conftest stub otherwise leaves every position unpriced).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import data.paper_account_store as pas
from pilots import paper_portfolio as pp
from settings import settings

NOW = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)


def _naive(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def store():
    """Write-mode store on the isolated per-test DB (creates the tables)."""
    s = pas.PaperAccountStore()
    with pas.session_scope(s.Session) as session:
        acc = session.query(pas.PaperAccount).filter_by(id=1).first()
        if acc is None:
            session.add(pas.PaperAccount(id=1, cash_balance=10_000.0))
        else:
            acc.cash_balance = 10_000.0
    return s


def _add_position(store, symbol, strategy_id, qty, avg, *, entry=None, snapshot_indicators=None):
    snap_id = None
    with pas.session_scope(store.Session) as session:
        if snapshot_indicators is not None:
            snap_id = f"snap-{symbol}-{strategy_id}"
            session.add(pas.PaperEntrySnapshot(
                snapshot_id=snap_id, symbol=symbol, strategy_id=strategy_id,
                entry_ts=_naive(entry or NOW), entry_price=avg, side="BUY", qty=qty,
                key_indicators_json=json.dumps(snapshot_indicators),
            ))
        session.add(pas.PaperPosition(
            symbol=symbol, strategy_id=strategy_id, qty=qty, avg_entry_price=avg,
            entry_ts=_naive(entry) if entry else None, entry_snapshot_id=snap_id,
        ))


def _add_closed(store, symbol, strategy_id, pnl, reason="signal_sell", trade_id=None):
    with pas.session_scope(store.Session) as session:
        session.add(pas.PaperClosedTrade(
            trade_id=trade_id, strategy_id=strategy_id, symbol=symbol, side="SELL", qty=1.0,
            entry_ts=_naive(NOW - timedelta(days=3)), entry_price=100.0,
            exit_ts=_naive(NOW - timedelta(days=1)), exit_price=100.0 + pnl,
            commission=0.0, realized_pnl=pnl, close_reason=reason,
            exit_context_json='{"big": "context"}',
        ))


@pytest.fixture
def marks(monkeypatch, tmp_path):
    # A per-test OUTPUT_DIR: the state-snapshot sector test writes
    # state_snapshot.json there, and the session OUTPUT_DIR is shared by every
    # xdist worker, so another worker's detail test could read its "Energy".
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "output")
    prices: dict = {}
    monkeypatch.setattr(pas, "_fetch_stock_prices", lambda symbols: {s: prices[s] for s in symbols if s in prices})
    return prices


# ---------------------------------------------------------------------------
# classify_owner
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sid,kind,label", [
    ("main_pipeline", "main_pipeline", "main_pipeline"),
    ("module/momentum", "module", "momentum"),
    ("rulearm/s3_entry_rules/C", "rulearm", "s3_entry_rules/C"),
    ("Manual Trade", "manual", "Manual Trade"),
    ("manual_quick", "manual", "manual_quick"),
    ("macd-trend/MACD_LongShort", "pilot", "macd-trend/MACD_LongShort"),
    (None, "other", "untagged"),
    ("untagged", "other", "untagged"),
    ("hedge", "other", "hedge"),
])
def test_classify_owner(sid, kind, label):
    assert pp.classify_owner(sid) == (kind, label)


# ---------------------------------------------------------------------------
# compute_portfolio
# ---------------------------------------------------------------------------

def test_empty_ledger_has_honest_nulls(store, marks):
    out = pp.compute_portfolio(now=NOW)
    assert out["error"] is None
    assert out["positions"] == [] and out["owners"] == []
    assert out["unrealized_pl"] is None
    assert out["account"]["equity"] == pytest.approx(10_000.0)
    assert out["realized"]["trades"] == 0
    assert out["realized"]["win_rate"] is None
    assert out["realized"]["realized_pnl"] is None
    assert out["realized"]["main_pipeline"]["win_rate"] is None
    assert out["track_record"] == {"closed": 0, "target": 50, "reason": None}
    assert out["concentration"]["largest"] is None and out["concentration"]["top5_pct"] is None


def test_owner_kinds_short_exposure_and_unpriced(store, marks):
    entry = NOW - timedelta(days=2)
    _add_position(store, "AAA", "main_pipeline", 10, 100.0, entry=entry)      # +100
    _add_position(store, "BBB", "module/momentum", 5, 50.0, entry=entry)     # -25
    _add_position(store, "CCC", "rulearm/s3/C", 1, 20.0)                     # unpriced
    _add_position(store, "DDD", "Manual Trade", 2, 10.0)                     # +4
    _add_position(store, "SPY", "macd-trend/MACD_LongShort", -2, 500.0)      # short, +20
    _add_position(store, "EEE", "untagged", 1, 30.0)                         # flat
    marks.update({"AAA": 110.0, "BBB": 45.0, "DDD": 12.0, "SPY": 490.0, "EEE": 30.0})

    out = pp.compute_portfolio(now=NOW)
    pos = {(p["symbol"], p["strategy_id"]): p for p in out["positions"]}
    assert {p["owner_kind"] for p in out["positions"]} == {"main_pipeline", "module", "rulearm", "manual", "pilot", "other"}
    assert pos[("AAA", "main_pipeline")]["counts_toward_track_record"] is True
    assert pos[("BBB", "module/momentum")]["owner_label"] == "momentum"
    assert all(not p["counts_toward_track_record"] for p in out["positions"] if p["owner_kind"] != "main_pipeline")
    assert pos[("AAA", "main_pipeline")]["holding_days"] == pytest.approx(2.0)
    assert pos[("DDD", "Manual Trade")]["entry_ts"] is None and pos[("DDD", "Manual Trade")]["holding_days"] is None

    short = pos[("SPY", "macd-trend/MACD_LongShort")]
    assert short["side"] == "short" and short["market_value"] == pytest.approx(-980.0)
    assert short["unrealized_pl"] == pytest.approx(20.0)
    assert short["unrealized_pl_pct"] > 0  # a winning short is a positive %

    unpriced = pos[("CCC", "rulearm/s3/C")]
    for k in ("current_price", "market_value", "unrealized_pl", "unrealized_pl_pct", "pct_of_equity"):
        assert unpriced[k] is None
    assert out["unpriced_positions"] == 1

    acct = out["account"]
    long_v = 1100.0 + 225.0 + 24.0 + 30.0
    assert acct["long_value"] == pytest.approx(long_v)
    assert acct["short_value"] == pytest.approx(-980.0)
    assert acct["gross_exposure"] == pytest.approx(long_v + 980.0)
    assert acct["net_exposure"] == pytest.approx(long_v - 980.0)
    # Equity is the store's own number (the /account endpoint's): unpriced at cost.
    assert acct["equity"] == pytest.approx(pas.PaperAccountStore(readonly=True).get_account().equity)
    assert acct["gross_pct"] == pytest.approx(acct["gross_exposure"] / acct["equity"])
    assert out["unrealized_pl"] == pytest.approx(100.0 - 25.0 + 4.0 + 20.0 + 0.0)

    owners = out["owners"]
    assert owners[0]["owner_kind"] == "main_pipeline"
    assert [o["owner_kind"] for o in owners] == ["main_pipeline", "pilot", "module", "rulearm", "manual", "other"]
    rulearm = next(o for o in owners if o["owner_kind"] == "rulearm")
    assert rulearm["unpriced_positions"] == 1 and rulearm["unrealized_pl"] is None
    pilot = next(o for o in owners if o["owner_kind"] == "pilot")
    assert pilot["short_value"] == pytest.approx(-980.0) and pilot["net_value"] == pytest.approx(-980.0)


def test_contributors_and_detractors_sign_rules(store, marks):
    for i in range(7):
        _add_position(store, f"W{i}", "main_pipeline", 1, 100.0)
        marks[f"W{i}"] = 100.0 + (i + 1)
    _add_position(store, "L1", "main_pipeline", 1, 100.0)
    _add_position(store, "FLAT", "main_pipeline", 1, 100.0)
    marks.update({"L1": 90.0, "FLAT": 100.0})

    out = pp.compute_portfolio(now=NOW)
    gains = [m["unrealized_pl"] for m in out["contributors"]]
    assert len(gains) == 5 and all(g > 0 for g in gains) and gains == sorted(gains, reverse=True)
    assert gains[0] == pytest.approx(7.0)
    assert [m["symbol"] for m in out["detractors"]] == ["L1"]  # negative only, never padded


def test_multi_owner_symbols_and_concentration(store, marks):
    _add_position(store, "STX", "main_pipeline", 2, 100.0)
    _add_position(store, "STX", "module/momentum", 1, 100.0)
    _add_position(store, "ONE", "main_pipeline", 1, 10.0)
    marks.update({"STX": 100.0, "ONE": 10.0})
    out = pp.compute_portfolio(now=NOW)
    multi = out["concentration"]["multi_owner_symbols"]
    assert multi == [{"symbol": "STX", "strategy_ids": ["main_pipeline", "module/momentum"], "net_value": pytest.approx(300.0)}]
    assert out["concentration"]["largest"]["symbol"] == "STX"
    assert out["concentration"]["top5_pct"] == pytest.approx(310.0 / out["account"]["equity"])


def test_realized_and_main_pipeline_subset(store, marks):
    _add_closed(store, "A", "main_pipeline", 10.0, "signal_sell")
    _add_closed(store, "B", "main_pipeline", -5.0, "stop_atr")
    _add_closed(store, "C", "module/momentum", -1.0, "signal_sell")
    out = pp.compute_portfolio(now=NOW)
    r = out["realized"]
    assert r["trades"] == 3 and r["wins"] == 1 and r["losses"] == 2
    assert r["realized_pnl"] == pytest.approx(4.0) and r["win_rate"] == pytest.approx(1 / 3)
    assert r["by_close_reason"][0] == {"close_reason": "signal_sell", "trades": 2, "realized_pnl": pytest.approx(9.0)}
    assert r["main_pipeline"] == {"trades": 2, "realized_pnl": pytest.approx(5.0), "win_rate": pytest.approx(0.5)}
    assert out["track_record"]["closed"] == 2 and out["track_record"]["target"] == 50


def test_store_failure_is_empty_shape_with_error():
    class Boom:
        def get_open_positions(self):
            raise RuntimeError("db locked")

    out = pp.compute_portfolio(store=Boom(), now=NOW)
    assert "db locked" in out["error"]
    assert out["account"] is None and out["positions"] == []
    assert out["track_record"]["closed"] is None and out["track_record"]["reason"]


# ---------------------------------------------------------------------------
# compute_position_detail
# ---------------------------------------------------------------------------

def test_detail_stop_from_entry_atr(store, marks, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.0)
    _add_position(store, "MFIN", "main_pipeline", 10, 10.0, entry=NOW - timedelta(days=5),
                  snapshot_indicators={"atr_at_entry": 0.5})
    _add_position(store, "MFIN", "module/momentum", 3, 10.0)
    marks["MFIN"] = 9.9
    out = pp.compute_position_detail("mfin", now=NOW)
    assert out["error"] is None and out["symbol"] == "MFIN"
    legs = {leg["strategy_id"]: leg for leg in out["legs"]}
    stop = legs["main_pipeline"]["stop"]
    assert stop["level"] == pytest.approx(9.0) and stop["atr"] == pytest.approx(0.5)
    assert stop["multiple"] == 2.0 and stop["atr_source"] == "entry_snapshot"
    assert stop["distance_pct"] == pytest.approx(9.9 / 9.0 - 1)
    assert legs["main_pipeline"]["stop_reason"] is None
    assert legs["module/momentum"]["stop"] is None and "main_pipeline" in legs["module/momentum"]["stop_reason"]
    assert out["net_qty"] == pytest.approx(13.0) and out["net_value"] == pytest.approx(13 * 9.9)


def test_detail_no_entry_atr_is_null_with_reason(store, marks, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.0)
    _add_position(store, "AAA", "main_pipeline", 1, 10.0)  # no snapshot
    _add_position(store, "BBB", "main_pipeline", 1, 10.0, snapshot_indicators={"rsi": 40})
    marks.update({"AAA": 10.0, "BBB": 10.0})
    a = pp.compute_position_detail("AAA", now=NOW)["legs"][0]
    b = pp.compute_position_detail("BBB", now=NOW)["legs"][0]
    assert a["stop"] is None and "no entry ATR" in a["stop_reason"]
    assert b["stop"] is None and "atr_at_entry" in b["stop_reason"]


def test_detail_stop_off_and_short(store, marks, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 0.0)
    _add_position(store, "AAA", "main_pipeline", 1, 10.0, snapshot_indicators={"atr_at_entry": 0.5})
    _add_position(store, "SHRT", "main_pipeline", -1, 10.0, snapshot_indicators={"atr_at_entry": 0.5})
    marks.update({"AAA": 10.0, "SHRT": 10.0})
    a = pp.compute_position_detail("AAA", now=NOW)["legs"][0]
    s = pp.compute_position_detail("SHRT", now=NOW)["legs"][0]
    assert a["stop"] is None and "off" in a["stop_reason"]
    assert s["stop"] is None and "longs only" in s["stop_reason"]


def test_detail_no_bars_and_orders_closed_shape(store, marks):
    _add_position(store, "AAA", "main_pipeline", 1, 10.0)
    _add_closed(store, "AAA", "main_pipeline", 2.0)
    marks["AAA"] = 10.0
    out = pp.compute_position_detail("AAA", now=NOW)
    assert out["price_history"] is None and "no stored daily bars" in out["price_history_reason"]
    assert out["sector"] is None and out["sector_reason"]
    assert len(out["closed_trades"]) == 1
    assert "exit_context_json" not in out["closed_trades"][0]
    assert out["closed_trades"][0]["realized_pnl"] == pytest.approx(2.0)
    # Each closed trade carries its entry/exit session (a recorded value or None).
    labels = {None, "pre", "regular", "post"}
    assert out["closed_trades"][0]["entry_session"] in labels
    assert out["closed_trades"][0]["exit_session"] in labels
    assert out["orders"] == []


def test_detail_price_history_from_stored_bars(store, marks, monkeypatch):
    import pandas as pd
    import data.historical_store as hs

    idx = pd.date_range("2026-08-01", periods=100, freq="B")
    frame = pd.DataFrame({"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": [float(i + 1) for i in range(100)],
                          "Volume": 1.0}, index=idx)
    frame.iloc[5, frame.columns.get_loc("Close")] = float("nan")
    monkeypatch.setattr(hs.HistoricalStore, "read_stored_bars", lambda self, symbol, lookback_days=3650: frame)
    out = pp.compute_position_detail("NOTHELD", now=NOW)
    pts = out["price_history"]["points"]
    assert len(pts) == 60 and pts[-1]["close"] == 100.0
    assert [p["date"] for p in pts] == sorted(p["date"] for p in pts)


def test_detail_sector_from_state_snapshot(store, marks):
    (settings.OUTPUT_DIR).mkdir(parents=True, exist_ok=True)
    (settings.OUTPUT_DIR / "state_snapshot.json").write_text(
        json.dumps({"signals": [{"symbol": "AAA", "sector": "Energy"}]}), encoding="utf-8")
    try:
        out = pp.compute_position_detail("AAA", now=NOW)
        assert out["sector"] == "Energy" and out["sector_reason"] is None
    finally:
        (settings.OUTPUT_DIR / "state_snapshot.json").unlink()


def test_detail_not_held_symbol(store, marks):
    out = pp.compute_position_detail("ZZZ", now=NOW)
    assert out["legs"] == [] and out["net_qty"] == 0.0 and out["net_value"] is None
    assert out["error"] is None


def test_detail_store_failure_is_empty_shape():
    class Boom:
        def get_open_positions(self):
            raise RuntimeError("nope")

    out = pp.compute_position_detail("AAA", store=Boom(), now=NOW)
    assert out["legs"] == [] and "nope" in out["error"]


# ---------------------------------------------------------------------------
# endpoints
# ---------------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    import api.pilots_api as pilots_api

    monkeypatch.setattr(settings, "STATE_API_TOKEN", None)
    return TestClient(pilots_api.app, client=("127.0.0.1", 54125))


_PORTFOLIO_KEYS = {"generated_at", "error", "account", "unrealized_pl", "unpriced_positions", "positions",
                   "owners", "contributors", "detractors", "concentration", "realized", "track_record",
                   # Per-ledger totals (main + paper-sleeves ledger), the paper-sleeves switch's PR 2.
                   "ledgers"}
_DETAIL_KEYS = {"generated_at", "symbol", "error", "legs", "net_qty", "net_value", "sector", "sector_reason",
                "price_history", "price_history_reason", "orders", "closed_trades"}


def test_portfolio_endpoint_200_shape(store, marks, client):
    _add_position(store, "AAA", "main_pipeline", 1, 10.0)
    marks["AAA"] = 11.0
    resp = client.get("/pilots/paper-broker/portfolio")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == _PORTFOLIO_KEYS and body["positions"][0]["symbol"] == "AAA"


def test_detail_endpoint_200_shape_and_not_held(store, marks, client):
    resp = client.get("/pilots/paper-broker/positions/ZZZ/detail")
    assert resp.status_code == 200
    assert set(resp.json()) == _DETAIL_KEYS and resp.json()["legs"] == []


def test_existing_positions_route_still_resolves(store, marks, client):
    assert isinstance(client.get("/pilots/paper-broker/positions").json(), list)


def test_endpoints_never_500_when_store_raises(monkeypatch, client):
    def boom(*a, **k):
        raise RuntimeError("store exploded")

    monkeypatch.setattr(pas, "PaperAccountStore", boom)
    p = client.get("/pilots/paper-broker/portfolio")
    d = client.get("/pilots/paper-broker/positions/AAA/detail")
    assert p.status_code == 200 and "store exploded" in p.json()["error"]
    assert d.status_code == 200 and "store exploded" in d.json()["error"]


def test_endpoints_never_500_when_helper_raises(monkeypatch, client):
    def boom(*a, **k):
        raise RuntimeError("helper exploded")

    monkeypatch.setattr(pp, "compute_portfolio", boom)
    monkeypatch.setattr(pp, "compute_position_detail", boom)
    p = client.get("/pilots/paper-broker/portfolio")
    d = client.get("/pilots/paper-broker/positions/AAA/detail")
    assert p.status_code == 200 and set(p.json()) == _PORTFOLIO_KEYS and "helper exploded" in p.json()["error"]
    assert d.status_code == 200 and set(d.json()) == _DETAIL_KEYS and "helper exploded" in d.json()["error"]


# ---------------------------------------------------------------------------
# extended-hours session fields (pilots.paper_sessions)
# ---------------------------------------------------------------------------

def test_portfolio_positions_carry_entry_session(store, marks):
    marks.update({"AAPL": 110.0, "MSFT": 210.0})
    _add_position(store, "AAPL", "main_pipeline", 2.0, 100.0, entry=NOW,
                  snapshot_indicators={"session": "pre", "ext_quote": {"bid": 99.9, "ask": 100.1,
                                                                        "fill_side": "ask"}})
    _add_position(store, "MSFT", "main_pipeline", 1.0, 200.0, entry=NOW)  # legacy: no snapshot
    rows = {r["symbol"]: r for r in pp.compute_portfolio(now=NOW)["positions"]}
    assert rows["AAPL"]["entry_session"] == "pre"
    assert rows["AAPL"]["entry_session_source"] == "entry_snapshot"
    assert rows["AAPL"]["entry_ext_quote"]["ask"] == 100.1
    assert rows["AAPL"]["entry_ext_quote"]["bid_size"] is None
    assert rows["MSFT"]["entry_session"] is None and rows["MSFT"]["entry_session_source"] is None
    assert rows["MSFT"]["session_error"] is None


def test_detail_closed_trades_carry_exit_session_and_drop_the_context(store, marks):
    with pas.session_scope(store.Session) as session:
        session.add(pas.PaperClosedTrade(
            strategy_id="main_pipeline", symbol="AAPL", side="SELL", qty=1.0,
            entry_ts=_naive(NOW - timedelta(days=3)), entry_price=100.0,
            exit_ts=_naive(NOW - timedelta(days=1)), exit_price=101.0, commission=0.0,
            realized_pnl=1.0, close_reason="signal_sell",
            exit_context_json=json.dumps({"exit_session": "post", "ext_quote": {"bid": 101.0}}),
        ))
    _add_closed(store, "AAPL", "main_pipeline", 2.0)  # legacy context: exit unknown
    out = pp.compute_position_detail("AAPL", now=NOW)
    sessions = sorted((t["exit_session"] or "") for t in out["closed_trades"])
    assert sessions == ["", "post"]
    assert all("exit_context_json" not in t for t in out["closed_trades"])
    post = next(t for t in out["closed_trades"] if t["exit_session"] == "post")
    assert post["exit_session_source"] == "exit_context" and post["exit_ext_quote"]["bid"] == 101.0
    assert post["entry_session"] is None  # no entry snapshot recorded


def test_session_enrichment_failure_never_breaks_the_portfolio(store, marks, monkeypatch):
    from pilots import paper_sessions

    def _boom(rows, store=None, **kw):
        raise RuntimeError("sessions broke")

    monkeypatch.setattr(paper_sessions, "enrich_positions", _boom)
    marks["AAPL"] = 110.0
    _add_position(store, "AAPL", "main_pipeline", 2.0, 100.0, entry=NOW)
    out = pp.compute_portfolio(now=NOW)
    assert out["error"] is None and len(out["positions"]) == 1
    row = out["positions"][0]
    assert row["entry_session"] is None and "sessions broke" in row["session_error"]


class _InfoStore(pas.PaperAccountStore):
    """A store whose entry read also returns ``entry_snapshot_id`` (one query)."""

    def open_position_entry_info_by_strategy(self, strategy_ids):
        ids = [str(i) for i in strategy_ids]
        with pas.session_scope(self.Session) as session:
            rows = session.query(pas.PaperPosition.strategy_id, pas.PaperPosition.symbol,
                                 pas.PaperPosition.entry_ts, pas.PaperPosition.entry_snapshot_id).filter(
                pas.PaperPosition.qty != 0, pas.PaperPosition.strategy_id.in_(ids)).all()
        return {(str(a), str(b).upper()): (c, d) for a, b, c, d in rows}


def test_detail_enriches_only_the_requested_symbols_legs(store, marks, monkeypatch):
    from pilots import paper_sessions

    seen = []
    real = paper_sessions.enrich_positions

    def _spy(rows, store=None, **kw):
        seen.append([r["symbol"] for r in rows])
        return real(rows, store, **kw)

    monkeypatch.setattr(paper_sessions, "enrich_positions", _spy)
    marks.update({"AAPL": 110.0, "MSFT": 200.0, "NVDA": 300.0})
    _add_position(store, "AAPL", "main_pipeline", 2.0, 100.0, entry=NOW)
    _add_position(store, "AAPL", "module/x", 1.0, 100.0, entry=NOW)
    _add_position(store, "MSFT", "main_pipeline", 1.0, 190.0, entry=NOW)
    _add_position(store, "NVDA", "main_pipeline", 1.0, 290.0, entry=NOW)
    out = pp.compute_position_detail("AAPL", now=NOW)
    assert seen == [["AAPL", "AAPL"]]
    assert len(out["legs"]) == 2 and all("entry_session" in leg for leg in out["legs"])
    seen.clear()
    pp.compute_position_detail("ZZZZ", now=NOW)  # not held: nothing to enrich
    assert all(rows == [] for rows in seen)
    seen.clear()
    assert len(pp.compute_portfolio(now=NOW)["positions"]) == 4
    assert len(seen) == 1 and sorted(seen[0]) == ["AAPL", "AAPL", "MSFT", "NVDA"]


def test_portfolio_reuses_snapshot_ids_without_a_second_positions_read(marks, monkeypatch):
    from pilots import paper_sessions

    s = _InfoStore()
    with pas.session_scope(s.Session) as session:
        if session.query(pas.PaperAccount).filter_by(id=1).first() is None:
            session.add(pas.PaperAccount(id=1, cash_balance=10_000.0))
    marks["AAPL"] = 110.0
    _add_position(s, "AAPL", "main_pipeline", 2.0, 100.0, entry=NOW,
                  snapshot_indicators={"rsi": 50.0})

    def _no_requery(*a, **k):
        raise AssertionError("_open_position_snapshot_ids must not run when snapshot_ids are passed")

    monkeypatch.setattr(paper_sessions, "_open_position_snapshot_ids", _no_requery)
    for out in (pp.compute_portfolio(store=s, now=NOW), pp.compute_position_detail("AAPL", store=s, now=NOW)):
        row = (out.get("positions") or out["legs"])[0]
        assert row.get("session_error") is None
        assert row["entry_session"] is not None or row["entry_session_source"] is None


def test_compute_portfolio_marks_the_positions_once(store, marks, monkeypatch):
    """One DB read and one live mark per /portfolio (was two: get_open_positions
    then get_account each priced every position)."""
    _add_position(store, "AAPL", "main_pipeline", 10.0, 100.0)
    marks["AAPL"] = 110.0
    calls = []
    real = pas._fetch_stock_prices
    monkeypatch.setattr(pas, "_fetch_stock_prices", lambda symbols: calls.append(list(symbols)) or real(symbols))

    out = pp.compute_portfolio(now=NOW)

    assert calls == [["AAPL"]]
    assert out["error"] is None
    assert out["account"]["equity"] == pytest.approx(10_000.0 + 1_100.0)
    assert out["positions"][0]["market_value"] == pytest.approx(1_100.0)
