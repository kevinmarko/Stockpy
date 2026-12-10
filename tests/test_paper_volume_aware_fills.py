"""Volume-aware paper fills: square-root impact, participation cap, unknown cap.

.claude/paper_volume_aware_fills_implementation_plan.md (audit P3/P4). Sync tests
driving the broker via asyncio.run(), like tests/test_fmp_paper_broker.py.
"""
import asyncio
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from execution import paper_liquidity as pl
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.cost_model import TieredCostModel
from execution.extended_quotes import ExtQuote
from execution.fmp_paper_broker import FMPPaperBroker, PAPER_UNKNOWN_CAP_TIER
from execution.paper_liquidity import LiquidityInfo

_ET = ZoneInfo("America/New_York")
PRE_NOW = datetime(2026, 11, 30, 7, 0, tzinfo=_ET).astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Cost model
# ---------------------------------------------------------------------------

_OLD_KEYS = {"commission", "spread", "slippage", "sec_fee", "taf", "total_bps", "total_dollars"}


def test_no_impact_kwargs_returns_the_old_dict_exactly():
    m = TieredCostModel()
    for side in ("buy", "sell"):
        for cap in (None, 3e12, 5e9, 5e8, 1e8):
            out = m.calculate_cost(side, 1000, 100.0, "market", cap)
            assert set(out) == _OLD_KEYS
    # Pinned pre-change numbers ($100k order, large cap, market): 5.50 bp buy.
    out = m.calculate_cost("buy", 1000, 100.0, "market", None)
    assert out["total_bps"] == pytest.approx(5.5)
    assert m.get_liquidity_tier(None) == "large_cap"


def test_square_root_impact_matches_the_formula():
    m = TieredCostModel()
    out = m.calculate_cost("buy", 10_000, 10.0, "market", 5e8, adv_shares=200_000, daily_vol=0.04)
    expected_frac = 1.0 * 0.04 * math.sqrt(10_000 / 200_000)
    assert out["participation"] == pytest.approx(0.05)
    assert out["impact_bps"] == pytest.approx(expected_frac * 1e4)
    assert out["impact"] == pytest.approx(10_000 * 10.0 * expected_frac)
    assert out["impact_note"] is None
    base = m.calculate_cost("buy", 10_000, 10.0, "market", 5e8)
    assert out["total_dollars"] == pytest.approx(base["total_dollars"] + out["impact"])


@pytest.mark.parametrize("adv,vol,needle", [
    (None, 0.02, "average daily volume unknown"),
    (float("nan"), 0.02, "average daily volume unknown"),
    (0.0, 0.02, "average daily volume unknown"),
    (1e6, None, "daily volatility unknown"),
    (1e6, float("inf"), "daily volatility unknown"),
])
def test_unknown_liquidity_is_no_impact_with_a_reason(adv, vol, needle):
    out = TieredCostModel().calculate_cost("buy", 100, 50.0, market_impact=True, adv_shares=adv, daily_vol=vol)
    assert out["impact"] == 0.0
    assert out["impact_bps"] is None  # not measured, never 0 presented as measured
    assert needle in out["impact_note"]


def test_spread_paid_fill_is_not_charged_impact():
    out = TieredCostModel().calculate_cost(
        "buy", 100, 50.0, "limit", spread_paid=True, adv_shares=1e4, daily_vol=0.03,
    )
    assert out["impact"] == 0.0 and "touch" in out["impact_note"]
    assert out["participation"] == pytest.approx(0.01)


def test_unknown_cap_tier_override():
    m = TieredCostModel()
    assert m.get_liquidity_tier(None, "mid_cap") == "mid_cap"
    assert m.get_liquidity_tier(float("nan"), "mid_cap") == "mid_cap"
    assert m.get_liquidity_tier(None, "no_such_tier") == "large_cap"
    assert m.get_liquidity_tier(3e12, "mid_cap") == "large_cap"  # a measured cap wins
    mid = m.calculate_cost("buy", 100, 100.0, "market", None, unknown_cap_tier="mid_cap")
    assert mid["spread"] == pytest.approx(100 * 100.0 * 3.0 / 2 / 1e4)


# ---------------------------------------------------------------------------
# Liquidity lookup
# ---------------------------------------------------------------------------

def _bars(n=25, volume=1_000_000.0, vol=0.02, seed=0):
    rng = np.random.default_rng(seed)
    r = rng.normal(0.0, vol, n)
    close = 100.0 * np.exp(np.cumsum(r))
    idx = pd.date_range("2026-10-01", periods=n, freq="B")
    return pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close,
                         "Volume": np.full(n, volume)}, index=idx)


def test_adv_and_vol_from_bars():
    bars = _bars()
    adv, sessions, dvol, notes = pl._from_bars(bars)
    assert adv == pytest.approx(1_000_000.0) and sessions == pl.ADV_SESSIONS
    want = float(np.log(bars["Close"].tail(pl.ADV_SESSIONS + 1)).diff().dropna().std(ddof=1))
    assert dvol == pytest.approx(want)
    assert notes == []


def test_too_few_sessions_is_unknown():
    adv, _, dvol, notes = pl._from_bars(_bars(n=5))
    assert adv is None and dvol is None
    assert any("sessions" in n for n in notes)


def test_profile_fallback_for_adv_and_market_cap(monkeypatch):
    monkeypatch.setattr(pl, "_fetch_daily_bars", lambda s: (_ for _ in ()).throw(RuntimeError("down")))
    monkeypatch.setattr(pl, "_fetch_profile", lambda s: {"averageVolume": 4.5e7, "marketCap": 5e12})
    info = pl.get_liquidity("aapl", need_market_cap=True)
    assert info.adv_shares == 4.5e7 and info.adv_source == "fmp_profile"
    assert info.market_cap == 5e12 and info.daily_vol is None
    assert any("daily bars unavailable" in n for n in info.notes)


def test_everything_unknown_never_raises(monkeypatch):
    monkeypatch.setattr(pl, "_fetch_daily_bars", lambda s: None)
    monkeypatch.setattr(pl, "_fetch_profile", lambda s: None)
    info = pl.get_liquidity("XYZ", need_market_cap=True)
    assert info.adv_shares is None and info.daily_vol is None and info.market_cap is None
    assert "ADV unknown" in info.notes


def test_cache_complete_result_is_reused(monkeypatch):
    calls = []
    monkeypatch.setattr(pl, "_fetch_daily_bars", lambda s: calls.append(s) or _bars())
    pl.get_liquidity("AAA")
    pl.get_liquidity("AAA")
    assert calls == ["AAA"]


def _age_cache(seconds):
    with pl._CACHE_LOCK:
        for k, (t, failed, v) in list(pl._CACHE.items()):
            pl._CACHE[k] = (t - seconds, failed, v)


def test_answered_missing_data_is_negative_cached_for_the_day(monkeypatch):
    calls = []
    monkeypatch.setattr(pl, "_fetch_daily_bars", lambda s: calls.append(s) or _bars(n=3))
    monkeypatch.setattr(pl, "_fetch_profile", lambda s: calls.append("p") or {"marketCap": 1e9})
    for _ in range(3):
        info = pl.get_liquidity("BBB")
        assert info.adv_shares is None
    _age_cache(pl._RETRY_FAILED_SECONDS + 1)
    pl.get_liquidity("BBB")
    assert calls == ["BBB", "p"]  # one bars fetch, one profile fetch, all day


def test_failed_fetch_is_retried_after_the_retry_window(monkeypatch):
    calls = []

    def boom(s):
        calls.append(s)
        raise RuntimeError("outage")

    monkeypatch.setattr(pl, "_fetch_daily_bars", boom)
    pl.get_liquidity("CCC")
    pl.get_liquidity("CCC")
    assert len(calls) == 1
    _age_cache(pl._RETRY_FAILED_SECONDS + 1)
    pl.get_liquidity("CCC")
    assert len(calls) == 2


def test_profile_cached_separately_and_fetched_only_when_needed(monkeypatch):
    bars, prof = [], []
    monkeypatch.setattr(pl, "_fetch_daily_bars", lambda s: bars.append(s) or _bars())
    monkeypatch.setattr(pl, "_fetch_profile", lambda s: prof.append(s) or {"marketCap": 1e9})
    assert pl.get_liquidity("DDD").market_cap is None and prof == []
    assert pl.get_liquidity("DDD", need_market_cap=True).market_cap == 1e9
    assert pl.get_liquidity("DDD", need_market_cap=True).market_cap == 1e9
    assert bars == ["DDD"] and prof == ["DDD"]


def test_cold_lookup_is_single_flight(monkeypatch):
    import threading
    import time as _t

    calls = []
    gate = threading.Event()

    def slow(s):
        calls.append(s)
        gate.wait(2.0)
        return _bars()

    monkeypatch.setattr(pl, "_fetch_daily_bars", slow)
    out = []
    ts = [threading.Thread(target=lambda: out.append(pl.get_liquidity("EEE"))) for _ in range(5)]
    for t in ts:
        t.start()
    _t.sleep(0.2)
    gate.set()
    for t in ts:
        t.join(5.0)
    assert calls == ["EEE"]
    assert len(out) == 5 and all(i.adv_shares == pytest.approx(1_000_000.0) for i in out)


# ---------------------------------------------------------------------------
# Broker: regular hours
# ---------------------------------------------------------------------------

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


def _liq(adv=None, vol=None, cap=None):
    return LiquidityInfo(symbol="X", adv_shares=adv, adv_source="daily_bars" if adv else None,
                         daily_vol=vol, market_cap=cap, profile_checked=True,
                         notes=[] if adv else ["ADV unknown"])


def _submit(tmp_path, intent, *, price, market_cap, liq, broker=None):
    b = broker or FMPPaperBroker(db_url=_db(tmp_path))
    row = {"symbol": intent.symbol, "price": price}
    if market_cap is not None:
        row["marketCap"] = market_cap
    with patch("data.fmp_client.quote", return_value=[row]), \
            patch("execution.paper_liquidity.get_liquidity", return_value=liq):
        return b, asyncio.run(b.submit_order(intent))


def _order_row(b, coid):
    con = sqlite3.connect(str(b.store.engine.url.database))
    try:
        return con.execute(
            "SELECT qty, filled_qty, status FROM paper_orders WHERE client_order_id=?", (coid,)
        ).fetchone()
    finally:
        con.close()


def test_liquid_large_cap_fills_in_full_with_small_impact(tmp_path):
    b, r = _submit(tmp_path, _intent(qty=100.0), price=200.0, market_cap=3e12,
                   liq=_liq(adv=5e7, vol=0.015))
    assert r.status == OrderStatus.FILLED and r.filled_qty == 100.0
    fc = r.fill_context
    assert fc["cap_qty"] == pytest.approx(0.05 * 5e7)
    assert fc["impact_bps"] == pytest.approx(0.015 * math.sqrt(100 / 5e7) * 1e4)
    assert fc["impact_bps"] < 1.0
    assert fc["market_cap_source"] == "quote" and fc["liquidity_tier"] == "large_cap"


def test_thin_small_cap_partially_fills_at_the_cap(tmp_path):
    b, r = _submit(tmp_path, _intent(qty=15_000.0, symbol="THIN"), price=10.0, market_cap=5e8,
                   liq=_liq(adv=200_000.0, vol=0.04))
    assert r.status == OrderStatus.PARTIALLY_FILLED
    assert r.filled_qty == 10_000.0
    assert "partially filled 10000 of 15000" in r.error_message
    assert _order_row(b, "c1") == (15_000.0, 10_000.0, "partially_filled")
    pos = {p.symbol: p for p in b.store.get_open_positions()}
    assert pos["THIN"].qty == pytest.approx(10_000.0)
    event = asyncio.run(b.stream_queue.get())
    assert event.event_type == "partial_fill" and event.filled_qty == 10_000.0
    # Cash moved for 10,000 shares only, impact included at 5% participation.
    impact = 10_000 * 10.0 * 0.04 * math.sqrt(0.05)
    assert r.fill_context["impact_dollars"] == pytest.approx(impact)
    expected_cost = TieredCostModel().calculate_cost(
        "buy", 10_000, 10.0, "market", 5e8, adv_shares=200_000.0, daily_vol=0.04,
    )["total_dollars"]
    (tmp_path / "fresh").mkdir()
    start_cash = FMPPaperBroker(db_url=_db(tmp_path / "fresh")).store.get_account().cash
    assert b.store.get_account().cash == pytest.approx(start_cash - 100_000.0 - expected_cost)


def test_partial_fill_retry_is_a_noop_returning_the_stored_partial(tmp_path):
    b, r1 = _submit(tmp_path, _intent(qty=15_000.0, symbol="THIN"), price=10.0, market_cap=5e8,
                    liq=_liq(adv=200_000.0, vol=0.04))
    cash1 = b.store.get_account().cash
    _, r2 = _submit(tmp_path, _intent(qty=15_000.0, symbol="THIN"), price=11.0, market_cap=5e8,
                    liq=_liq(adv=200_000.0, vol=0.04), broker=b)
    assert r2.status == OrderStatus.PARTIALLY_FILLED
    assert r2.filled_qty == 10_000.0 and r2.filled_avg_price == 10.0
    assert b.store.get_account().cash == pytest.approx(cash1)
    pos = {p.symbol: p for p in b.store.get_open_positions()}
    assert pos["THIN"].qty == pytest.approx(10_000.0)


def test_store_apply_fill_partial_row_is_terminal(tmp_path):
    b = FMPPaperBroker(db_url=_db(tmp_path))
    ok = b.store.apply_fill("p1", "ZZZ", "buy", 10.0, 5.0, status="partially_filled", ordered_qty=40.0)
    assert ok
    cash = b.store.get_account().cash
    assert b.store.apply_fill("p1", "ZZZ", "buy", 10.0, 5.0, status="partially_filled", ordered_qty=40.0)
    assert b.store.get_account().cash == pytest.approx(cash)
    assert _order_row(b, "p1") == (40.0, 10.0, "partially_filled")
    stored = b.store.get_filled_order("p1")
    assert stored.status == OrderStatus.PARTIALLY_FILLED and stored.filled_qty == 10.0


def test_cap_rounding_to_zero_rejects_with_reason(tmp_path):
    b, r = _submit(tmp_path, _intent(qty=5.0, symbol="DUST"), price=1.0, market_cap=1e7,
                   liq=_liq(adv=10.0, vol=0.05))
    assert r.status == OrderStatus.REJECTED
    assert "leaves nothing" in r.error_message and r.fill_context["cap_qty"] == pytest.approx(0.5)
    assert b.store.get_open_positions() == []


def test_fractional_order_capped_fractionally(tmp_path):
    b, r = _submit(tmp_path, _intent(qty=2.5, symbol="FRAC"), price=10.0, market_cap=1e9,
                   liq=_liq(adv=30.0, vol=0.02))
    assert r.status == OrderStatus.PARTIALLY_FILLED and r.filled_qty == pytest.approx(1.5)


def test_unknown_adv_fills_in_full_with_no_impact_and_a_reason(tmp_path):
    b, r = _submit(tmp_path, _intent(qty=1e5), price=1.0, market_cap=3e12, liq=_liq())
    assert r.status == OrderStatus.FILLED and r.filled_qty == 1e5
    fc = r.fill_context
    assert fc["cap_qty"] is None and fc["impact_bps"] is None
    assert "average daily volume unknown" in fc["impact_note"]
    assert any("no participation cap" in n for n in fc["notes"])


def test_unknown_market_cap_uses_the_fmp_profile(tmp_path):
    b, r = _submit(tmp_path, _intent(), price=50.0, market_cap=None, liq=_liq(adv=1e6, vol=0.02, cap=5e8))
    assert r.fill_context["market_cap_source"] == "fmp_profile"
    assert r.fill_context["liquidity_tier"] == "small_cap"


def test_still_unknown_market_cap_is_priced_at_the_mid_tier(tmp_path):
    b = FMPPaperBroker(db_url=_db(tmp_path))
    with patch.object(b.cost_model, "calculate_cost", wraps=b.cost_model.calculate_cost) as spy:
        _, r = _submit(tmp_path, _intent(), price=50.0, market_cap=None, liq=_liq(), broker=b)
    assert PAPER_UNKNOWN_CAP_TIER == "mid_cap"
    assert spy.call_args.kwargs["unknown_cap_tier"] == "mid_cap"
    assert r.fill_context["liquidity_tier"] == "mid_cap"
    assert "unknown" in r.fill_context["market_cap_source"]


def test_impact_switch_off_restores_the_old_cost(tmp_path, monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MARKET_IMPACT_ENABLED", False)
    b = FMPPaperBroker(db_url=_db(tmp_path))
    with patch.object(b.cost_model, "calculate_cost", wraps=b.cost_model.calculate_cost) as spy:
        _, r = _submit(tmp_path, _intent(), price=50.0, market_cap=None,
                       liq=_liq(adv=1e6, vol=0.02, cap=5e8), broker=b)
    kw = spy.call_args.kwargs
    assert "adv_shares" not in kw and "unknown_cap_tier" not in kw and "market_impact" not in kw
    assert kw["market_cap"] is None  # profile not consulted: legacy unknown -> large_cap
    assert r.status == OrderStatus.FILLED


def test_cap_disabled_by_zero(tmp_path, monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_ADV_PARTICIPATION", 0.0)
    _, r = _submit(tmp_path, _intent(qty=15_000.0), price=10.0, market_cap=5e8,
                   liq=_liq(adv=200_000.0, vol=0.04))
    assert r.status == OrderStatus.FILLED and r.filled_qty == 15_000.0
    assert r.fill_context["impact_bps"] == pytest.approx(0.04 * math.sqrt(15_000 / 200_000) * 1e4)


def _backdate_orders(b, days=2):
    con = sqlite3.connect(str(b.store.engine.url.database))
    try:
        con.execute("UPDATE paper_orders SET timestamp = datetime(timestamp, ?)", (f"-{days} days",))
        con.commit()
    finally:
        con.close()


def test_sell_of_held_position_is_capped_too(tmp_path):
    b, _ = _submit(tmp_path, _intent(qty=8_000.0, symbol="THIN", client_order_id="b1"),
                   price=10.0, market_cap=5e8, liq=_liq(adv=200_000.0, vol=0.04))
    _backdate_orders(b)  # the entry was on an earlier day: today's cap is untouched
    _, r = _submit(tmp_path, _intent(qty=8_000.0, symbol="THIN", side=OrderSide.SELL,
                                     client_order_id="s1"),
                   price=10.0, market_cap=5e8, liq=_liq(adv=100_000.0, vol=0.04), broker=b)
    assert r.status == OrderStatus.PARTIALLY_FILLED and r.filled_qty == 5_000.0
    pos = {p.symbol: p for p in b.store.get_open_positions()}
    assert pos["THIN"].qty == pytest.approx(3_000.0)


def test_short_collateral_is_checked_on_the_filled_qty(tmp_path):
    from execution.fmp_paper_broker import _short_kwargs

    it = _intent(qty=100.0, side=OrderSide.SELL, allow_short=True)
    assert _short_kwargs(it, 10.0, 40.0)["collateral_required"] == pytest.approx(400.0)
    assert _short_kwargs(it, 10.0)["collateral_required"] == pytest.approx(1000.0)


# ---------------------------------------------------------------------------
# Broker: extended hours (touch-size cap)
# ---------------------------------------------------------------------------

class _Book:
    def __init__(self, q):
        self.q = q

    def get(self, symbol, *, not_before=None, wait_seconds=None):
        return self.q, None


@pytest.fixture
def _pre_clock(monkeypatch):
    monkeypatch.setattr("execution.fmp_paper_broker._wall_clock_utc", lambda: PRE_NOW)
    monkeypatch.setattr("shared.market_hours.is_us_market_open_now", lambda now: False)


def _ext(tmp_path, qty, ask_size, liq):
    q = ExtQuote(symbol="AAPL", bid=99.9, ask=100.1, bid_size=100.0, ask_size=ask_size,
                 ts=PRE_NOW - timedelta(seconds=30))
    b = FMPPaperBroker(db_url=_db(tmp_path), quote_book=_Book(q))
    it = _intent(qty=qty, order_type=OrderType.LIMIT, limit_price=100.2, session="pre")
    with patch("execution.paper_liquidity.get_liquidity", return_value=liq):
        return b, asyncio.run(b.submit_order(it))


def test_extended_touch_size_is_disclosed_not_enforced(tmp_path, _pre_clock):
    # FMP does not document the aftermarket size unit (shares vs round lots),
    # so the touch size is reported, never a binding cap.
    b, r = _ext(tmp_path, 500.0, 200.0, _liq(adv=1e6, vol=0.02))
    assert r.status == OrderStatus.FILLED and r.filled_qty == 500.0
    assert r.filled_avg_price == 100.1
    fc = r.fill_context
    assert fc["cap_basis"] == "ext_adv_participation" and fc["cap_qty"] == pytest.approx(5000.0)
    assert fc["touch_size"] == 200.0 and fc["qty_over_touch_size"] == pytest.approx(2.5)
    assert any("exceeds the displayed touch size" in n for n in fc["notes"])
    assert fc["impact_bps"] is None and "touch" in fc["impact_note"]


def test_extended_adv_cap_partially_fills(tmp_path, _pre_clock):
    b, r = _ext(tmp_path, 500.0, 10_000.0, _liq(adv=40_000.0, vol=0.02))
    assert r.status == OrderStatus.PARTIALLY_FILLED
    assert r.fill_context["cap_basis"] == "ext_adv_participation"
    assert r.filled_qty == pytest.approx(0.005 * 40_000.0)
    assert _order_row(b, "c1") == (500.0, 200.0, "partially_filled")


def test_extended_unknown_adv_has_no_cap(tmp_path, _pre_clock):
    _, r = _ext(tmp_path, 500.0, None, _liq())
    assert r.status == OrderStatus.FILLED and r.filled_qty == 500.0
    assert "touch size unknown" in r.fill_context["notes"]
    assert any("no participation cap" in n for n in r.fill_context["notes"])


# ---------------------------------------------------------------------------
# Telemetry: partly closed main_pipeline positions in the state snapshot
# ---------------------------------------------------------------------------

def test_snapshot_lists_partially_closed_pipeline_positions():
    import main_orchestrator as mo
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore()  # the root conftest redirects it to a temp DB
    sid = mo.PIPELINE_STRATEGY_ID
    assert store.apply_fill("b1", "THIN", "buy", 100.0, 10.0, strategy_id=sid)
    assert store.apply_fill("s1", "THIN", "sell", 40.0, 10.0, strategy_id=sid,
                            status="partially_filled", ordered_qty=100.0)
    # A fully closed symbol with a partial earlier today is not listed.
    assert store.apply_fill("b2", "GONE", "buy", 10.0, 10.0, strategy_id=sid)
    assert store.apply_fill("s2", "GONE", "sell", 5.0, 10.0, strategy_id=sid,
                            status="partially_filled", ordered_qty=10.0)
    assert store.apply_fill("s3", "GONE", "sell", 5.0, 10.0, strategy_id=sid)
    # Another strategy's partial is not the pipeline's.
    assert store.apply_fill("b3", "OTHER", "buy", 10.0, 10.0, strategy_id="module/x")
    assert store.apply_fill("s4", "OTHER", "sell", 5.0, 10.0, strategy_id="module/x",
                            status="partially_filled", ordered_qty=10.0)
    rows = mo._paper_partial_exits_for_snapshot()
    assert rows == [{
        "symbol": "THIN", "ordered_qty": 100.0, "filled_qty": 40.0, "held_qty": 60.0,
        "partial_sells_today": 1, "last_partial_at": rows[0]["last_partial_at"],
    }]


def test_snapshot_partial_exits_is_none_when_unreadable(monkeypatch):
    import main_orchestrator as mo

    monkeypatch.setattr(
        "data.paper_account_store.PaperAccountStore.partially_filled_orders_between",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")),
    )
    assert mo._paper_partial_exits_for_snapshot() is None


# ---------------------------------------------------------------------------
# The cap is per symbol per ET day across the paper account, not per order
# ---------------------------------------------------------------------------

def test_cap_is_cumulative_per_symbol_per_day(tmp_path):
    liq = _liq(adv=200_000.0, vol=0.04)  # cap 10,000 shares a day
    b, r1 = _submit(tmp_path, _intent(qty=6_000.0, symbol="THIN", client_order_id="a"),
                    price=10.0, market_cap=5e8, liq=liq)
    assert r1.status == OrderStatus.FILLED and r1.fill_context["filled_today_before"] == 0.0
    # Another strategy, same symbol, same day: only 4,000 left.
    _, r2 = _submit(tmp_path, _intent(qty=6_000.0, symbol="THIN", client_order_id="b",
                                      strategy_id="other"),
                    price=10.0, market_cap=5e8, liq=liq, broker=b)
    assert r2.status == OrderStatus.PARTIALLY_FILLED and r2.filled_qty == 4_000.0
    assert r2.fill_context["filled_today_before"] == 6_000.0
    # Cap used up: a third order is rejected with the reason.
    _, r3 = _submit(tmp_path, _intent(qty=100.0, symbol="THIN", client_order_id="c"),
                    price=10.0, market_cap=5e8, liq=liq, broker=b)
    assert r3.status == OrderStatus.REJECTED
    assert "0 shares left today" in r3.error_message and "10000 already filled" in r3.error_message
    # Another symbol is unaffected.
    _, r4 = _submit(tmp_path, _intent(qty=100.0, symbol="ELSE", client_order_id="d"),
                    price=10.0, market_cap=5e8, liq=liq, broker=b)
    assert r4.status == OrderStatus.FILLED


def test_yesterdays_fills_do_not_count(tmp_path):
    liq = _liq(adv=200_000.0, vol=0.04)
    b, _ = _submit(tmp_path, _intent(qty=10_000.0, symbol="THIN", client_order_id="a"),
                   price=10.0, market_cap=5e8, liq=liq)
    _backdate_orders(b, days=1)
    _, r = _submit(tmp_path, _intent(qty=10_000.0, symbol="THIN", client_order_id="b",
                                     side=OrderSide.SELL),
                   price=10.0, market_cap=5e8, liq=liq, broker=b)
    assert r.status == OrderStatus.FILLED and r.filled_qty == 10_000.0


def test_unreadable_ledger_fails_closed_to_no_capacity(tmp_path, monkeypatch):
    b = FMPPaperBroker(db_url=_db(tmp_path))
    monkeypatch.setattr(b, "_filled_in_window", lambda symbol, ext_session, reduces: (None, "today's"))
    _, r = _submit(tmp_path, _intent(qty=100.0), price=10.0, market_cap=3e12,
                   liq=_liq(adv=5e7, vol=0.01), broker=b)
    assert r.status == OrderStatus.REJECTED
    assert any("unreadable" in n for n in r.fill_context["notes"])
    # Batch review 28 br010: an unreadable ledger is not "0 shares left today".
    assert "0 shares left" not in r.error_message
    assert r.error_message.startswith("participation cap unavailable (adv_participation: filled shares unreadable")
    assert not r.error_message.startswith("participation cap (")
    assert "leaves nothing of the 100-share order" in r.error_message


def test_unreadable_ledger_reject_is_logged_at_error_by_the_order_manager(tmp_path, caplog, monkeypatch):
    """Batch review 28 br010: only a real used-up cap is a WARNING; an
    unreadable ledger (cause unknown) stays an ERROR."""
    import logging

    from execution.kill_switch import GlobalKillSwitch
    from execution.order_manager import OrderManager

    liq = _liq(adv=5e7, vol=0.01)
    b = FMPPaperBroker(db_url=_db(tmp_path))
    monkeypatch.setattr(b, "_filled_in_window", lambda symbol, ext_session, reduces: (None, "today's"))
    om = OrderManager(b, kill_switch=GlobalKillSwitch(sentinel_file=tmp_path / "KS"), max_retries=0)
    caplog.set_level(logging.INFO)
    row = [{"symbol": "AAPL", "price": 10.0, "marketCap": 3e12}]
    with patch("data.fmp_client.quote", return_value=row), \
            patch("execution.paper_liquidity.get_liquidity", return_value=liq):
        r = asyncio.run(om.submit_order_with_idempotency(_intent(qty=100.0, client_order_id="unr1")))
    assert r.status == OrderStatus.REJECTED
    recs = [x for x in caplog.records if x.getMessage().startswith("Order not accepted")]
    assert len(recs) == 1 and recs[0].levelno == logging.ERROR
    assert "participation cap unavailable" in recs[0].getMessage()


# ---------------------------------------------------------------------------
# Cap-reject hygiene (2026-12-09: a CRAC ATR-stop SELL rejected every cycle as
# "3.52941e-07 shares left today" and logged at ERROR). Logging/message only:
# the outcome (REJECTED) is unchanged.
# ---------------------------------------------------------------------------

def test_cap_dust_room_is_shown_as_zero_shares_left(tmp_path):
    liq = _liq(adv=200_000.0, vol=0.04)  # cap 10,000 shares a day
    b, r1 = _submit(tmp_path, _intent(qty=9_999.9999997, symbol="THIN", client_order_id="a"),
                    price=10.0, market_cap=5e8, liq=liq)
    assert r1.status == OrderStatus.FILLED
    _, r2 = _submit(tmp_path, _intent(qty=80.5, symbol="THIN", client_order_id="b"),
                    price=10.0, market_cap=5e8, liq=liq, broker=b)
    assert r2.status == OrderStatus.REJECTED
    assert r2.error_message.startswith("participation cap (adv_participation: 0 shares left today")
    assert "e-07" not in r2.error_message
    assert 0 < r2.fill_context["cap_qty"] < 1e-6        # the recorded cap stays the true value


def test_order_manager_logs_a_cap_reject_at_warning_not_error(tmp_path, caplog):
    import logging

    from execution.kill_switch import GlobalKillSwitch
    from execution.order_manager import OrderManager

    liq = _liq(adv=200_000.0, vol=0.04)
    b = FMPPaperBroker(db_url=_db(tmp_path))
    om = OrderManager(b, kill_switch=GlobalKillSwitch(sentinel_file=tmp_path / "KS"), max_retries=0)
    caplog.set_level(logging.INFO)
    row = [{"symbol": "THIN", "price": 10.0, "marketCap": 5e8}]
    with patch("data.fmp_client.quote", return_value=row), \
            patch("execution.paper_liquidity.get_liquidity", return_value=liq):
        r1 = asyncio.run(om.submit_order_with_idempotency(
            _intent(qty=10_000.0, symbol="THIN", client_order_id="cap1")))
        r2 = asyncio.run(om.submit_order_with_idempotency(
            _intent(qty=100.0, symbol="THIN", client_order_id="cap2")))
    assert r1.status == OrderStatus.FILLED and r2.status == OrderStatus.REJECTED
    recs = [r for r in caplog.records if r.getMessage().startswith("Order not accepted")]
    assert len(recs) == 1 and recs[0].levelno == logging.WARNING
    assert "participation cap (" in recs[0].getMessage()
