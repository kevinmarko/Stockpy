"""Follow-up to #1481 (one round trip = one trade): readers that disagreed.

.claude/round_trip_followup_implementation_plan.md:
1. an operator exclusion covers the whole round trip in the freeze count,
   the probe gate and Kelly alike;
2. the Kelly pace sample merges round trips (== Kelly's count);
3. Edge Ratio scoring counts a round trip once;
4. a failed partial_close migration never makes closes fail;
5. any full fill clears a participation_cap stuck-exit entry.
"""
import asyncio
import logging
import sqlite3
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from execution import model_trade_policy as mtp
from execution import paper_liquidity as pl
from execution import stale_quote_rejects as sqr
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.fmp_paper_broker import FMPPaperBroker
from execution.paper_liquidity import LiquidityInfo

PIPE = "main_pipeline"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0.0, raising=False)
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_ADV_PARTICIPATION", 0.05, raising=False)
    monkeypatch.setattr("settings.settings.KELLY_SAMPLE_START_DATE", "", raising=False)
    sqr.reset()
    pl.reset_cache()
    yield
    sqr.reset()
    pl.reset_cache()


# ---------------------------------------------------------------------------
# 1. Exclusion is per round trip, in every reader
# ---------------------------------------------------------------------------

def _paper_round_trip(store):
    """THIN: a partial close (P&L 80) then the final close (P&L 120); FULL: one close."""
    assert store.apply_fill("b1", "THIN", "buy", 200.0, 10.0, strategy_id=PIPE)
    assert store.apply_fill("s1", "THIN", "sell", 100.0, 10.8, strategy_id=PIPE,
                            status="partially_filled", ordered_qty=200.0)
    assert store.apply_fill("s2", "THIN", "sell", 100.0, 11.2, strategy_id=PIPE)
    assert store.apply_fill("b2", "FULL", "buy", 10.0, 10.0, strategy_id=PIPE)
    assert store.apply_fill("s3", "FULL", "sell", 10.0, 11.0, strategy_id=PIPE)
    closed = store.get_full_closed_trades(limit=100)
    thin = sorted((t for t in closed if t["symbol"] == "THIN"), key=lambda t: t["trade_id"])
    assert [bool(t["partial_close"]) for t in thin] == [True, False]
    assert [round(t["realized_pnl"], 6) for t in thin] == [80.0, 120.0]
    return closed, thin


def _as_transactions_frame(closed):
    """The bridged ``trades`` rows Kelly reads (strategy/shares/notes columns)."""
    return pd.DataFrame([{
        "trade_id": 100 + i, "symbol": t["symbol"], "side": "long", "strategy": t["strategy_id"],
        "entry_ts": pd.Timestamp(t["entry_ts"]), "exit_ts": pd.Timestamp(t["exit_ts"]),
        "entry_price": t["entry_price"], "exit_price": t["exit_price"], "shares": t["qty"],
        "notes": ("Paper bridge (partial close), reason: x" if t["partial_close"]
                  else "Paper bridge, reason: x"),
    } for i, t in enumerate(closed)])


def test_excluding_one_close_excludes_the_whole_round_trip_everywhere(monkeypatch):
    import main_orchestrator as mo
    import scripts.feature_freeze_status as ffs
    from data.paper_account_store import PaperAccountStore

    closed, thin = _paper_round_trip(PaperAccountStore())  # conftest: temp DB
    partial = thin[0]
    # The operator excludes ONLY the partial close (paper trade_id match).
    monkeypatch.setitem(mtp.EXCLUDED_TRADES,
                        (partial["trade_id"], "THIN", str(partial["entry_ts"])), "test exclusion")
    assert ffs.EXCLUDED_TRADES is mtp.EXCLUDED_TRADES

    # Freeze count: FULL only -- never THIN's final close as if it were the round trip.
    s = ffs.summarize(closed, [])
    assert s["closed_pipeline_trades"] == 1 and s["closed_pipeline_rows"] == 1
    assert s["total_realized_pnl"] == pytest.approx(10.0)
    assert sorted(e["trade_id"] for e in s["excluded_pipeline_trades"]) == \
        sorted(t["trade_id"] for t in thin)
    assert all(e["reason"].startswith("test exclusion") for e in s["excluded_pipeline_trades"])

    # Probe gate: the same count.
    assert mo._model_paper_closed_count() == 1

    # Paper-ledger filter and Kelly's transactions-ledger sample: the same trade.
    kept = mtp.filter_model_trades(pd.DataFrame(closed), strategy_col="strategy_id", ledger="paper")
    assert list(kept["symbol"]) == ["FULL"]
    sample = mtp.group_round_trips_df(
        mtp.filter_model_trades(_as_transactions_frame(closed), strategy_col="strategy")
    )
    assert list(sample["symbol"]) == ["FULL"]


def test_excluding_the_final_close_also_drops_the_partial():
    df = pd.DataFrame([
        {"trade_id": 1, "symbol": "THIN", "side": "buy", "strategy_id": PIPE,
         "entry_ts": "2026-11-20T15:00:00", "partial_close": True},
        {"trade_id": 2, "symbol": "THIN", "side": "buy", "strategy_id": PIPE,
         "entry_ts": "2026-11-20T15:00:00", "partial_close": False},
        # Same symbol, another position (different entry): kept.
        {"trade_id": 3, "symbol": "THIN", "side": "buy", "strategy_id": PIPE,
         "entry_ts": "2026-11-22T15:00:00", "partial_close": False},
    ])
    with patch.dict(mtp.EXCLUDED_TRADES, {(2, "THIN", "2026-11-20T15:00:00"): "x"}):
        kept = mtp.filter_model_trades(df, strategy_col="strategy_id", ledger="paper")
    assert list(kept["trade_id"]) == [3]
    # No exclusions: the frame is untouched.
    assert len(mtp.filter_model_trades(df, strategy_col="strategy_id", ledger="paper")) == 3


# ---------------------------------------------------------------------------
# 2. Kelly pace counts what Kelly counts
# ---------------------------------------------------------------------------

def _three_close_positions(n_pos):
    rows = []
    for i in range(n_pos):
        entry = pd.Timestamp("2026-10-01 15:00") + pd.Timedelta(days=i)
        for j, (px, q) in enumerate([(101.0, 10.0), (103.0, 10.0), (99.0, 20.0)]):
            rows.append({
                "trade_id": 10 * i + j, "symbol": f"S{i}", "side": "long", "strategy": PIPE,
                "entry_ts": entry, "exit_ts": entry + pd.Timedelta(days=j + 1),
                "entry_price": 100.0, "exit_price": px, "shares": q,
                "notes": ("Paper bridge (partial close), reason: x" if j < 2
                          else "Paper bridge, reason: x"),
            })
    return pd.DataFrame(rows)


def test_kelly_pace_sample_equals_kelly_count():
    from sizing import kelly
    from sizing.kelly_pace import collect_kelly_pace

    df = _three_close_positions(12)
    assert len(df) == 36
    _w, n, _n_all, _tag = kelly.aggregate_kelly_lower_bound(df, fraction=0.25, cap=0.1, n_bootstraps=20)
    pace = collect_kelly_pace(df)
    assert n == 12 and pace["n_sample"] == 12


# ---------------------------------------------------------------------------
# 3. Edge Ratio scoring counts a round trip once
# ---------------------------------------------------------------------------

def test_edge_ratio_scoring_sees_one_trade_per_round_trip(monkeypatch):
    from pipeline import advisory_inputs as ai

    seen = {}

    def fake_scoring(closed, bars, **kw):
        seen["n"] = len(closed)
        return {}

    monkeypatch.setattr("sizing.kelly.cached_closed_trades", lambda store: _three_close_positions(4))
    monkeypatch.setattr("evaluation_engine.scoring_edge_ratios", fake_scoring)
    ai.build_scoring_edge_ratio_map({"S0": pd.DataFrame({"Close": [1.0]})}, store=object())
    assert seen["n"] == 4


# ---------------------------------------------------------------------------
# 4. A failed partial_close migration never breaks closes
# ---------------------------------------------------------------------------

def test_failed_partial_close_alter_leaves_closes_working(tmp_path, monkeypatch, caplog):
    import data.paper_account_store as pas

    url = "sqlite:///" + str(tmp_path / "paper.db")
    pas.PaperAccountStore(db_url=url).release()
    con = sqlite3.connect(str(tmp_path / "paper.db"))
    try:
        con.execute("ALTER TABLE paper_closed_trades DROP COLUMN partial_close")
        con.commit()
    finally:
        con.close()

    real_create = pas.create_db_engine

    def locked_engine(u):
        eng = real_create(u)

        @event.listens_for(eng, "before_cursor_execute")
        def _lock(conn, cursor, statement, params, context, executemany):
            if "ADD COLUMN partial_close" in statement:
                raise OperationalError(statement, params, Exception("database is locked"))

        return eng

    monkeypatch.setattr(pas, "create_db_engine", locked_engine)
    with caplog.at_level(logging.WARNING, logger=pas.logger.name):
        store = pas.PaperAccountStore(db_url=url)
    assert any("paper_closed_trades columns failed" in r.getMessage() and r.levelno == logging.WARNING
               for r in caplog.records)
    assert store.apply_fill("b1", "AAA", "buy", 10.0, 10.0, strategy_id=PIPE)
    assert store.apply_fill("s1", "AAA", "sell", 4.0, 11.0, strategy_id=PIPE,
                            status="partially_filled", ordered_qty=10.0)
    assert store.apply_fill("s2", "AAA", "sell", 6.0, 12.0, strategy_id=PIPE)
    rows = store.get_full_closed_trades(limit=10)
    assert len(rows) == 2 and all(r["partial_close"] is None for r in rows)  # untagged, never merged


# ---------------------------------------------------------------------------
# 5. Any full fill clears a participation_cap stuck-exit entry
# ---------------------------------------------------------------------------

def test_full_fill_with_adv_unknown_clears_a_capped_exit(tmp_path):
    b = FMPPaperBroker(db_url="sqlite:///" + str(tmp_path / "paper.db"))
    assert b.store.apply_fill("p0", "THIN", "buy", 3_000.0, 10.0, strategy_id=PIPE)
    sqr.record("THIN", OrderSide.SELL, quote_age_seconds=None, reason="cap",
               strategy_id=PIPE, kind="participation_cap")
    assert len(sqr.stuck_exits(["THIN"])) == 1
    liq = LiquidityInfo(symbol="THIN", adv_shares=None, adv_source=None, daily_vol=None,
                        market_cap=5e8, profile_checked=True, notes=["adv unknown"])
    intent = OrderIntent(strategy_id=PIPE, symbol="THIN", side=OrderSide.SELL, qty=3_000.0,
                         order_type=OrderType.MARKET, client_order_id="x1")
    with patch("data.fmp_client.quote", return_value=[{"symbol": "THIN", "price": 10.0,
                                                         "marketCap": 5e8}]), \
            patch("execution.paper_liquidity.get_liquidity", return_value=liq):
        r = asyncio.run(b.submit_order(intent))
    assert r.status == OrderStatus.FILLED and r.fill_context["cap_budget"] is None
    assert sqr.stuck_exits(["THIN"]) == []
