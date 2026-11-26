"""Post-merge review fixes for #1461 (volume-aware paper fills).

.claude/batch3_review_fixes_implementation_plan.md:
1. exits get their own participation-cap budget; extended hours count only
   that session's fills; a capped exit shows in paper_stuck_exits;
2. one position round trip is one freeze trade and one Kelly sample;
3. a cold liquidity lookup waits a bounded time for another thread's fetch;
4. empty daily bars are a retried failure, not a day-long "no data".
"""
import asyncio
import sqlite3
import threading
import time as _time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from execution import paper_liquidity as pl
from execution import stale_quote_rejects as sqr
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.extended_quotes import ExtQuote
from execution.fmp_paper_broker import FMPPaperBroker
from execution.model_trade_policy import group_round_trips_df, merge_round_trips
from execution.paper_liquidity import LiquidityInfo

_ET = ZoneInfo("America/New_York")
PIPE = "main_pipeline"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0.0, raising=False)
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_ADV_PARTICIPATION", 0.05, raising=False)
    monkeypatch.setattr("settings.settings.PAPER_EXT_MAX_ADV_PARTICIPATION", 0.005, raising=False)
    sqr.reset()
    pl.reset_cache()
    yield
    sqr.reset()
    pl.reset_cache()


def _db(tmp_path):
    return "sqlite:///" + str(tmp_path / "paper.db")


def _intent(**kw):
    d = dict(strategy_id=PIPE, symbol="THIN", side=OrderSide.BUY, qty=100.0,
             order_type=OrderType.MARKET, client_order_id="c1")
    d.update(kw)
    return OrderIntent(**d)


def _liq(adv):
    return LiquidityInfo(symbol="THIN", adv_shares=adv, adv_source="daily_bars",
                         daily_vol=0.04, market_cap=5e8, profile_checked=True, notes=[])


def _submit(b, intent, liq, price=10.0):
    with patch("data.fmp_client.quote", return_value=[{"symbol": intent.symbol, "price": price,
                                                         "marketCap": 5e8}]), \
            patch("execution.paper_liquidity.get_liquidity", return_value=liq):
        return asyncio.run(b.submit_order(intent))


def _sql(b, stmt, args=()):
    con = sqlite3.connect(str(b.store.engine.url.database))
    try:
        con.execute(stmt, args)
        con.commit()
    finally:
        con.close()


def _set_order_ts(b, coid, ts_utc_naive):
    _sql(b, "UPDATE paper_orders SET timestamp=? WHERE client_order_id=?",
         (ts_utc_naive.isoformat(sep=" "), coid))


def _backdate_all(b, days=2):
    _sql(b, "UPDATE paper_orders SET timestamp = datetime(timestamp, ?)", (f"-{days} days",))


def _hold(b, strategy_id, qty, coid):
    """A position opened on an earlier day (its buy is outside today's cap)."""
    assert b.store.apply_fill(coid, "THIN", "buy", qty, 10.0, strategy_id=strategy_id)
    _backdate_all(b)


# ---------------------------------------------------------------------------
# 1. Exit budget (regular hours)
# ---------------------------------------------------------------------------

def test_entries_cannot_use_up_a_stop_loss_budget(tmp_path):
    # ADV 200k -> 10,000-share daily cap.
    b = FMPPaperBroker(db_url=_db(tmp_path))
    _hold(b, PIPE, 3_000.0, "p0")
    r1 = _submit(b, _intent(strategy_id="module/x", qty=10_000.0, client_order_id="e1"), _liq(200_000.0))
    assert r1.status == OrderStatus.FILLED and r1.fill_context["cap_budget"] == "entry"
    # A further entry is out of room (unchanged entry rule) ...
    r2 = _submit(b, _intent(strategy_id="module/y", qty=100.0, client_order_id="e2"), _liq(200_000.0))
    assert r2.status == OrderStatus.REJECTED
    # ... but the pipeline's stop-loss exit has its own budget.
    r3 = _submit(b, _intent(side=OrderSide.SELL, qty=3_000.0, client_order_id="x1"), _liq(200_000.0))
    assert r3.status == OrderStatus.FILLED and r3.filled_qty == 3_000.0
    fc = r3.fill_context
    assert fc["cap_budget"] == "exit" and fc["filled_today_before"] == 0.0
    assert fc["cap_qty"] == pytest.approx(10_000.0)
    assert sqr.stuck_exits(["THIN"]) == []


def test_exit_budget_counts_only_reducing_fills_and_records_stuck_exits(tmp_path):
    b = FMPPaperBroker(db_url=_db(tmp_path))
    _hold(b, "module/a", 8_000.0, "a0")
    assert b.store.apply_fill("p0", "THIN", "buy", 8_000.0, 10.0, strategy_id=PIPE)
    _backdate_all(b)
    liq = _liq(200_000.0)
    ra = _submit(b, _intent(strategy_id="module/a", side=OrderSide.SELL, qty=8_000.0,
                            client_order_id="a1"), liq)
    assert ra.status == OrderStatus.FILLED
    # 10,000 - 8,000 reducing shares already today = 2,000 left for the next exit.
    rp = _submit(b, _intent(side=OrderSide.SELL, qty=8_000.0, client_order_id="p1"), liq)
    assert rp.status == OrderStatus.PARTIALLY_FILLED and rp.filled_qty == pytest.approx(2_000.0)
    assert rp.fill_context["filled_today_before"] == pytest.approx(8_000.0)
    (row,) = sqr.stuck_exits(["THIN"])
    assert row["kind"] == "participation_cap" and row["reject_count"] == 1
    assert row["quote_age_seconds"] is None and "6000 still held" in row["reason"]
    # The remainder is rejected this day; the stuck entry counts it.
    rr = _submit(b, _intent(side=OrderSide.SELL, qty=6_000.0, client_order_id="p2"), liq)
    assert rr.status == OrderStatus.REJECTED and "leaves nothing" in rr.error_message
    (row,) = sqr.stuck_exits(["THIN"])
    assert row["reject_count"] == 2 and row["kind"] == "participation_cap"


def test_full_exit_fill_clears_a_capped_exit_entry(tmp_path):
    b = FMPPaperBroker(db_url=_db(tmp_path))
    _hold(b, PIPE, 3_000.0, "p0")
    sqr.record("THIN", OrderSide.SELL, quote_age_seconds=None, reason="cap",
               strategy_id=PIPE, kind="participation_cap")
    r = _submit(b, _intent(side=OrderSide.SELL, qty=3_000.0, client_order_id="x1"), _liq(200_000.0))
    assert r.status == OrderStatus.FILLED
    assert sqr.stuck_exits(["THIN"]) == []


def test_unknown_position_falls_back_to_the_stricter_entry_budget(tmp_path, monkeypatch):
    b = FMPPaperBroker(db_url=_db(tmp_path))
    _hold(b, PIPE, 3_000.0, "p0")
    _submit(b, _intent(strategy_id="module/x", qty=10_000.0, client_order_id="e1"), _liq(200_000.0))
    monkeypatch.setattr(b, "_reduces_existing_position", lambda intent: False)
    r = _submit(b, _intent(side=OrderSide.SELL, qty=3_000.0, client_order_id="x1"), _liq(200_000.0))
    assert r.status == OrderStatus.REJECTED and r.fill_context["cap_budget"] == "entry"


def test_stale_quote_rows_keep_their_kind():
    sqr.record("CRAC", "sell", quote_age_seconds=1200.0, reason="old", strategy_id=PIPE)
    (row,) = sqr.stuck_exits(["CRAC"])
    assert row["kind"] == "stale_quote"


# ---------------------------------------------------------------------------
# 1. Extended hours count only that session's fills
# ---------------------------------------------------------------------------

POST_NOW = datetime(2026, 11, 30, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
REGULAR_TODAY = datetime(2026, 11, 30, 11, 0, tzinfo=_ET).astimezone(timezone.utc).replace(tzinfo=None)


class _Book:
    def __init__(self, q):
        self.q = q

    def get(self, symbol, *, not_before=None, wait_seconds=None):
        return self.q, None


@pytest.fixture
def _post_clock(monkeypatch):
    monkeypatch.setattr("execution.fmp_paper_broker._wall_clock_utc", lambda: POST_NOW)
    monkeypatch.setattr("execution.stale_quote_rejects._now_utc", lambda: POST_NOW)
    monkeypatch.setattr("shared.market_hours.is_us_market_open_now", lambda now: False)


def _post_broker(tmp_path):
    q = ExtQuote(symbol="THIN", bid=9.99, ask=10.01, bid_size=1e6, ask_size=1e6,
                 ts=POST_NOW - timedelta(seconds=30))
    return FMPPaperBroker(db_url=_db(tmp_path), quote_book=_Book(q))


def _post_intent(**kw):
    side = kw.get("side", OrderSide.BUY)
    return _intent(order_type=OrderType.LIMIT, session="post",
                   limit_price=10.5 if side == OrderSide.BUY else 9.5, **kw)


def _post_submit(b, intent, adv):
    with patch("execution.paper_liquidity.get_liquidity", return_value=_liq(adv)):
        return asyncio.run(b.submit_order(intent))


def test_regular_hours_entries_do_not_zero_the_post_market_exit_budget(tmp_path, _post_clock):
    # ADV 200k: the post-market cap is 0.005 x 200k = 1,000 shares.
    b = _post_broker(tmp_path)
    assert b.store.apply_fill("p0", "THIN", "buy", 800.0, 10.0, strategy_id=PIPE)
    _set_order_ts(b, "p0", REGULAR_TODAY - timedelta(days=3))
    # Sleeves bought 10,000 shares (5% of ADV) in today's regular session.
    assert b.store.apply_fill("e1", "THIN", "buy", 10_000.0, 10.0, strategy_id="module/x")
    _set_order_ts(b, "e1", REGULAR_TODAY)
    # Post-market ATR-stop exit: its own budget, this session's reducing fills only.
    r = _post_submit(b, _post_intent(side=OrderSide.SELL, qty=800.0, client_order_id="x1"), 200_000.0)
    assert r.status == OrderStatus.FILLED and r.filled_qty == 800.0
    fc = r.fill_context
    assert fc["cap_budget"] == "exit" and fc["filled_today_before"] == 0.0
    assert fc["cap_qty"] == pytest.approx(1_000.0) and "post-market session" in fc["cap_window"]


def test_post_market_entry_counts_only_the_post_session(tmp_path, _post_clock):
    b = _post_broker(tmp_path)
    assert b.store.apply_fill("e1", "THIN", "buy", 10_000.0, 10.0, strategy_id="module/x")
    _set_order_ts(b, "e1", REGULAR_TODAY)
    r1 = _post_submit(b, _post_intent(strategy_id="module/y", qty=600.0, client_order_id="e2"), 200_000.0)
    assert r1.status == OrderStatus.FILLED and r1.fill_context["filled_today_before"] == 0.0
    # The ledger stamps the real wall clock; place that fill inside the faked post session.
    _set_order_ts(b, "e2", (POST_NOW - timedelta(minutes=10)).replace(tzinfo=None))
    # A second post-market entry sees the first one (same session): 400 left.
    r2 = _post_submit(b, _post_intent(strategy_id="module/z", qty=600.0, client_order_id="e3"), 200_000.0)
    assert r2.status == OrderStatus.PARTIALLY_FILLED and r2.filled_qty == pytest.approx(400.0)


def test_post_market_capped_exit_is_a_stuck_exit(tmp_path, _post_clock):
    b = _post_broker(tmp_path)
    assert b.store.apply_fill("p0", "THIN", "buy", 3_000.0, 10.0, strategy_id=PIPE)
    _set_order_ts(b, "p0", REGULAR_TODAY - timedelta(days=3))
    r = _post_submit(b, _post_intent(side=OrderSide.SELL, qty=3_000.0, client_order_id="x1"), 200_000.0)
    assert r.status == OrderStatus.PARTIALLY_FILLED and r.filled_qty == pytest.approx(1_000.0)
    (row,) = sqr.stuck_exits(["THIN"])
    assert row["kind"] == "participation_cap"


# ---------------------------------------------------------------------------
# 2. One round trip = one trade
# ---------------------------------------------------------------------------

def _row(tid, qty, entry, exit_, pnl, *, sid=PIPE, sym="THIN", entry_ts="2026-11-20T15:00:00",
         exit_ts="2026-11-24T15:00:00", reason="signal", partial=None):
    return {"partial_close": partial, "trade_id": tid, "strategy_id": sid, "symbol": sym, "side": "buy", "qty": qty,
            "entry_ts": entry_ts, "exit_ts": exit_ts, "entry_price": entry, "exit_price": exit_,
            "realized_pnl": pnl, "realized_pnl_pct": pnl / (entry * qty), "commission": 0.0,
            "close_reason": reason, "holding_period_days": 4.0}


def test_merge_three_partial_closes_into_one_trade():
    parts = [
        _row(1, 100.0, 10.0, 11.0, 100.0, exit_ts="2026-11-24T15:00:00", partial=True),
        _row(2, 100.0, 10.0, 12.0, 200.0, exit_ts="2026-11-25T15:00:00", partial=True),
        _row(3, 200.0, 10.0, 9.0, -200.0, exit_ts="2026-11-26T15:00:00", reason="stop", partial=False),
    ]
    (m,) = merge_round_trips(parts)
    assert m["qty"] == 400.0 and m["realized_pnl"] == pytest.approx(100.0)
    assert m["exit_price"] == pytest.approx((1100 + 1200 + 1800) / 400.0)
    assert m["entry_price"] == pytest.approx(10.0)
    assert m["realized_pnl_pct"] == pytest.approx(100.0 / 4000.0)
    assert m["trade_id"] == 1 and m["round_trip_trade_ids"] == [1, 2, 3]
    assert m["exit_ts"] == "2026-11-26T15:00:00" and m["close_reason"] == "stop"


def test_full_closes_and_other_strategies_are_never_merged():
    full = _row(9, 50.0, 20.0, 22.0, 100.0, sym="FULL")
    sleeve = _row(10, 100.0, 10.0, 11.0, 100.0, sid="module/x")
    pipe = _row(11, 100.0, 10.0, 11.0, 100.0)
    sleeve["partial_close"] = True  # the sleeve's partial never joins the pipeline's close
    no_entry = [_row(12, 1.0, 1.0, 2.0, 1.0, sym="OLD", entry_ts=None, partial=True),
                _row(13, 1.0, 1.0, 2.0, 1.0, sym="OLD", entry_ts=None)]
    out = merge_round_trips([full, sleeve, pipe] + no_entry)
    assert out[0] is full and out[1] is sleeve and out[2] is pipe
    assert out[3] is no_entry[0] and out[4] is no_entry[1]


def test_untagged_rows_sharing_a_key_are_never_regrouped():
    # Rows written before the partial_close tag (NULL) -- e.g. an old trim and
    # its final close -- keep counting as they always did.
    legacy = [_row(1, 50.0, 10.0, 11.0, 50.0, exit_ts="2026-11-01T15:00:00"),
              _row(2, 50.0, 10.0, 12.0, 100.0, exit_ts="2026-11-02T15:00:00")]
    out = merge_round_trips(legacy)
    assert len(out) == 2 and out[0] is legacy[0] and out[1] is legacy[1]


def test_freeze_count_is_one_per_round_trip_and_main_pipeline_only():
    import scripts.feature_freeze_status as ffs

    closed = [
        _row(1, 100.0, 10.0, 11.0, 100.0, exit_ts="2026-11-24T15:00:00", partial=True),
        _row(2, 100.0, 10.0, 12.0, 200.0, exit_ts="2026-11-25T15:00:00", partial=True),
        _row(3, 100.0, 10.0, 9.0, -100.0, exit_ts="2026-11-26T15:00:00", partial=False),
        _row(4, 50.0, 20.0, 19.0, -50.0, sym="FULL"),
        # Same symbol and entry_ts, but a sleeve: never counted, never merged.
        _row(5, 100.0, 10.0, 20.0, 1000.0, sid="module/x", partial=True),
    ]
    s = ffs.summarize(closed, [])
    assert s["closed_pipeline_trades"] == 2 and s["closed_pipeline_rows"] == 4
    assert s["total_realized_pnl"] == pytest.approx(150.0)
    assert s["win_rate"] == pytest.approx(0.5)


def test_freeze_count_unchanged_for_full_closes():
    import scripts.feature_freeze_status as ffs

    closed = [_row(i, 10.0, 10.0, 10.0 + (1 if i % 2 else -1), 10.0 if i % 2 else -10.0,
                   sym=f"S{i}") for i in range(1, 8)]
    own, _ = ffs.pipeline_owned(closed)
    assert own == closed and all(a is b for a, b in zip(own, closed))
    s = ffs.summarize(closed, [])
    assert s["closed_pipeline_trades"] == 7 == s["closed_pipeline_rows"]


def test_store_three_cycle_partial_exit_counts_as_one_freeze_trade(tmp_path):
    import scripts.feature_freeze_status as ffs
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore(db_url=_db(tmp_path))
    assert store.apply_fill("b1", "THIN", "buy", 300.0, 10.0, strategy_id=PIPE)
    assert store.apply_fill("s1", "THIN", "sell", 100.0, 11.0, strategy_id=PIPE,
                            status="partially_filled", ordered_qty=300.0)
    assert store.apply_fill("s2", "THIN", "sell", 100.0, 12.0, strategy_id=PIPE,
                            status="partially_filled", ordered_qty=200.0)
    assert store.apply_fill("s3", "THIN", "sell", 100.0, 9.0, strategy_id=PIPE)
    closed = store.get_full_closed_trades(limit=1000)
    assert len(closed) == 3
    assert sorted(bool(t["partial_close"]) for t in closed) == [False, True, True]
    s = ffs.summarize(closed, [])
    assert s["closed_pipeline_trades"] == 1 and s["closed_pipeline_rows"] == 3
    assert s["total_realized_pnl"] == pytest.approx(sum(t["realized_pnl"] for t in closed))
    assert s["total_realized_pnl"] == pytest.approx(200.0)


def _kelly_df(n_full, *, partial_group=True, sleeve=True):
    rows = []
    rng = np.random.default_rng(1)
    for i in range(n_full):
        ret = float(rng.normal(0.01, 0.05))
        rows.append({"trade_id": i, "symbol": f"S{i}", "side": "long", "strategy": PIPE,
                     "entry_ts": pd.Timestamp("2026-10-01") + pd.Timedelta(days=i),
                     "exit_ts": pd.Timestamp("2026-10-02") + pd.Timedelta(days=i),
                     "entry_price": 100.0, "exit_price": 100.0 * (1 + ret), "shares": 10.0})
    if partial_group:
        for j, (px, q) in enumerate([(110.0, 100.0), (120.0, 100.0), (90.0, 200.0)]):
            rows.append({"trade_id": 1000 + j, "symbol": "THIN", "side": "long", "strategy": PIPE,
                         "entry_ts": pd.Timestamp("2026-11-20 15:00"),
                         "exit_ts": pd.Timestamp("2026-11-24 15:00") + pd.Timedelta(days=j),
                         "entry_price": 100.0, "exit_price": px, "shares": q,
                         "notes": ("Paper bridge (partial close), reason: signal" if j < 2
                                   else "Paper bridge, reason: signal")})
    if sleeve:
        rows.append({"trade_id": 2000, "symbol": "THIN", "side": "long", "strategy": "module/x",
                     "entry_ts": pd.Timestamp("2026-11-20 15:00"),
                     "exit_ts": pd.Timestamp("2026-11-25 15:00"),
                     "entry_price": 100.0, "exit_price": 150.0, "shares": 100.0})
    return pd.DataFrame(rows)


def test_kelly_counts_a_three_cycle_exit_as_one_sample(monkeypatch):
    from sizing import kelly

    monkeypatch.setattr("settings.settings.KELLY_SAMPLE_START_DATE", "", raising=False)
    w, n, n_all, tag = kelly.aggregate_kelly_lower_bound(
        _kelly_df(31), fraction=0.25, cap=0.1, n_bootstraps=50,
    )
    assert n == 32 and n_all == 32  # 31 full + ONE round trip; the sleeve is filtered out
    grouped = group_round_trips_df(_kelly_df(0, sleeve=False))
    (only,) = grouped.to_dict("records")
    _, ret = kelly._clean_trade_returns(grouped)
    # (100x110 + 100x120 + 200x90) / 400 = 102.5 -> +2.5% on the whole position.
    assert only["exit_price"] == pytest.approx(102.5) and float(ret.iloc[0]) == pytest.approx(0.025)


def test_kelly_ledger_of_full_closes_is_unchanged(monkeypatch):
    from sizing import kelly

    monkeypatch.setattr("settings.settings.KELLY_SAMPLE_START_DATE", "", raising=False)
    df = _kelly_df(35, partial_group=False, sleeve=False)
    assert group_round_trips_df(df) is df
    w, n, n_all, tag = kelly.aggregate_kelly_lower_bound(df, fraction=0.25, cap=0.1, n_bootstraps=50)
    assert n == 35 and n_all == 35


# ---------------------------------------------------------------------------
# 3/4. paper_liquidity
# ---------------------------------------------------------------------------

def _bars(n=25):
    rng = np.random.default_rng(0)
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.02, n)))
    idx = pd.date_range("2026-10-01", periods=n, freq="B")
    return pd.DataFrame({"Close": close, "Volume": np.full(n, 1e6)}, index=idx)


def test_empty_bars_are_retried_not_cached_for_the_day(monkeypatch):
    calls = []
    answers = [pd.DataFrame(), _bars()]
    monkeypatch.setattr(pl, "_fetch_daily_bars", lambda s: calls.append(s) or answers[len(calls) - 1])
    info = pl.get_liquidity("EMPTY")
    assert info.adv_shares is None and any("daily bars empty" in n for n in info.notes)
    assert pl.get_liquidity("EMPTY").adv_shares is None and len(calls) == 1  # within the retry window
    monkeypatch.setattr(pl, "_RETRY_FAILED_SECONDS", 0.0)
    assert pl.get_liquidity("EMPTY").adv_shares == pytest.approx(1e6) and len(calls) == 2


def test_cold_lookup_wait_is_bounded(monkeypatch):
    gate = threading.Event()

    def slow(s):
        gate.wait(5.0)
        return _bars()

    monkeypatch.setattr(pl, "_fetch_daily_bars", slow)
    monkeypatch.setattr(pl, "_LOCK_WAIT_SECONDS", 0.2)
    first = []
    t = threading.Thread(target=lambda: first.append(pl.get_liquidity("SLOW")))
    t.start()
    _time.sleep(0.1)
    t0 = _time.monotonic()
    waiter = pl.get_liquidity("SLOW")
    assert _time.monotonic() - t0 < 2.0
    assert waiter.adv_shares is None and any("wait timed out" in n for n in waiter.notes)
    gate.set()
    t.join(5.0)
    assert first and first[0].adv_shares == pytest.approx(1e6)
    # The timed-out answer was not cached: the next read is the real one.
    assert pl.get_liquidity("SLOW").adv_shares == pytest.approx(1e6)


def test_readonly_store_on_an_unmigrated_db_reads_closed_trades_untagged(tmp_path):
    """The freeze script opens a read-only store; on a database the daemon has
    not migrated yet (no partial_close column) closed trades still read, and
    read as untagged (never merged)."""
    from data.paper_account_store import PaperAccountStore

    url = _db(tmp_path)
    writer = PaperAccountStore(db_url=url)
    assert writer.apply_fill("b1", "AAA", "buy", 10.0, 10.0, strategy_id=PIPE)
    assert writer.apply_fill("s1", "AAA", "sell", 4.0, 11.0, strategy_id=PIPE)
    con = sqlite3.connect(str(tmp_path / "paper.db"))
    try:
        con.execute("ALTER TABLE paper_closed_trades DROP COLUMN partial_close")
        con.commit()
    finally:
        con.close()
    ro = PaperAccountStore(db_url=url, readonly=True)
    (row,) = ro.get_full_closed_trades(limit=10)
    assert row["symbol"] == "AAA" and row["partial_close"] is None


def test_orchestrator_probe_count_counts_a_round_trip_once(monkeypatch, tmp_path):
    import main_orchestrator as mo
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore()  # the root conftest redirects it to a temp DB
    assert store.apply_fill("b1", "THIN", "buy", 300.0, 10.0, strategy_id=PIPE)
    for coid, status in (("s1", "partially_filled"), ("s2", "partially_filled"), ("s3", "filled")):
        assert store.apply_fill(coid, "THIN", "sell", 100.0, 11.0, strategy_id=PIPE, status=status)
    assert store.apply_fill("b2", "FULL", "buy", 10.0, 10.0, strategy_id=PIPE)
    assert store.apply_fill("s4", "FULL", "sell", 10.0, 11.0, strategy_id=PIPE)
    assert mo._model_paper_closed_count() == 2
