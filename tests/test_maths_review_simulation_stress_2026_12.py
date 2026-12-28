"""Maths-review fixes: VectorBT regulatory fee, the backtrader ATR stop and cash
cap, and the historical stress replay's bar source and first-day return."""
from __future__ import annotations

import re
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import simulation_engine as sim

# ── 1. get_vbt_costs follows the cost model's SEC fee ──────────────────────


@pytest.mark.parametrize("rate", [0.0, 0.0000206, 0.0005])
def test_vbt_fee_follows_model_sec_rate(monkeypatch, rate):
    from execution import cost_model

    real = cost_model.TieredCostModel
    monkeypatch.setattr(cost_model, "TieredCostModel", lambda: real(sec_fee_rate=rate))
    model = real()
    half_spread = model.spread_bps_by_liquidity[model.get_liquidity_tier(None)] / 2.0

    fees, slippage = sim.get_vbt_costs(None)

    assert fees == pytest.approx((half_spread + rate * 10000 / 2) / 10000.0, abs=1e-15)
    assert slippage == model.slippage_bps_market_order / 10000.0


# ── 2. InstitutionalStrategy: ATR stop and cash cap ────────────────────────


def _bars(closes, half_range, opens=None, lows=None):
    closes = np.asarray(closes, dtype=float)
    opens = np.r_[closes[0], closes[:-1]] if opens is None else np.asarray(opens, dtype=float)
    frame = pd.DataFrame(
        {
            "open": opens,
            "high": np.maximum(opens, closes) + half_range,
            "low": np.minimum(opens, closes) - half_range,
            "close": closes,
            "volume": 1_000_000.0,
        },
        index=pd.date_range("2024-01-01", periods=len(closes), freq="B"),
    )
    for i, low in (lows or {}).items():
        frame.iloc[i, frame.columns.get_loc("low")] = low
    return frame


def _run(frame):
    """Run the strategy as run_backtrader_simulation wires it; return fills and positions."""
    import backtrader as bt
    from execution.cost_model import TieredCostCommissionInfo, TieredCostModel

    fills, positions = [], []

    class _Recorder(sim.InstitutionalStrategy):
        def notify_order(self, order):
            if order.status == order.Completed:
                fills.append(
                    {
                        "bar": len(self) - 1,
                        "buy": order.isbuy(),
                        "stop": order.exectype == bt.Order.Stop,
                        "size": order.executed.size,
                        "price": order.executed.price,
                    }
                )
            super().notify_order(order)

        def next(self):
            positions.append(self.position.size)
            super().next()

    cerebro = bt.Cerebro()
    cerebro.addstrategy(_Recorder, fast_ma=3, slow_ma=8, atr_period=5)
    cerebro.adddata(bt.feeds.PandasData(dataname=frame))
    cerebro.broker.setcash(100000.0)
    cerebro.broker.addcommissioninfo(
        TieredCostCommissionInfo(tiered_model=TieredCostModel(), market_cap=None, order_type="market")
    )
    strategy = cerebro.run()[0]
    return fills, positions, strategy


# A falling then rising series: the fast average crosses above the slow one once.
_WARMUP = list(np.linspace(110, 90, 20))
_RISE = list(np.linspace(92, 120, 12))


def _entry_bar(half_range):
    fills, _, _ = _run(_bars(_WARMUP + _RISE, half_range))
    return next(f["bar"] for f in fills if f["buy"])


def test_stop_hit_closes_position_once():
    entry = _entry_bar(4.0)
    closes = _WARMUP + _RISE
    closes = closes[: entry + 2] + [closes[entry + 1]] * 6
    # One intrabar spike down, far under entry - 2 ATR, that closes unchanged.
    fills, positions, strategy = _run(_bars(closes, 4.0, lows={entry + 2: 40.0}))

    buys = [f for f in fills if f["buy"]]
    sells = [f for f in fills if not f["buy"]]
    assert len(buys) == 1 and len(sells) == 1
    assert sells[0]["stop"] and sells[0]["bar"] == entry + 2
    assert sells[0]["price"] < buys[0]["price"]
    assert strategy.position.size == 0 and min(positions) >= 0


def test_crossover_exit_leaves_no_stop_behind():
    closes = _WARMUP + _RISE + [119, 118, 117, 116, 115, 114, 113, 112] + [60, 50, 40, 40]
    fills, positions, strategy = _run(_bars(closes, 6.0))

    sells = [f for f in fills if not f["buy"]]
    assert len(sells) == 1 and not sells[0]["stop"]
    assert strategy.position.size == 0 and min(positions) >= 0
    assert not strategy.broker.get_orders_open()


def test_exit_signal_on_the_fill_bar_cannot_open_a_short():
    # The averages cross down again on the bar the entry fills, then price falls
    # through both the exit and the stop.
    entry = _entry_bar(4.0)
    closes = (_WARMUP + _RISE)[:entry] + [60.0, 40.0, 30.0, 20.0, 15.0, 12.0]
    fills, positions, strategy = _run(_bars(closes, 4.0))

    assert [f["buy"] for f in fills] == [True, False]
    assert fills[0]["bar"] == entry and fills[1]["bar"] == entry + 1
    assert strategy.position.size == 0 and min(positions) >= 0
    assert not strategy.broker.get_orders_open()


def test_random_paths_never_go_short():
    rng = np.random.default_rng(7)
    for _ in range(60):
        closes = 100 * np.exp(np.cumsum(rng.normal(0, 0.03, 150)))
        _, positions, strategy = _run(_bars(closes, 1.0))
        assert min(positions) >= 0 and strategy.position.size >= 0


def test_small_atr_size_is_capped_by_cash():
    closes = list(np.linspace(100.2, 100.0, 20)) + list(np.linspace(100.01, 100.12, 12))
    fills, positions, strategy = _run(_bars(closes, 0.01))

    buys = [f for f in fills if f["buy"]]
    assert buys, "risk sizing above cash must be capped, not margin-rejected"
    assert 0 < buys[0]["size"] * buys[0]["price"] <= 100000.0
    assert strategy.broker.getcash() >= 0 and min(positions) >= 0


def test_entry_that_gaps_up():
    base = list(np.linspace(100.2, 100.0, 20)) + list(np.linspace(100.01, 100.12, 12))
    fills, _, _ = _run(_bars(base, 0.01))
    entry = next(f["bar"] for f in fills if f["buy"])

    for gap, trades in ((1.03, True), (1.20, False)):
        opens = np.r_[base[0], base[:-1]]
        closes = np.array(base, dtype=float)
        opens[entry] *= gap
        closes[entry:] *= gap
        opens[entry + 1:] = closes[entry:-1]
        fills, positions, strategy = _run(_bars(closes, 0.01, opens=opens))
        first = [f for f in fills if f["bar"] == entry]
        assert bool(first) is trades, gap
        assert strategy.broker.getcash() >= 0 and min(positions) >= 0


def test_fills_do_not_depend_on_future_bars():
    closes = _WARMUP + _RISE + [119, 117, 115, 113, 111, 109, 107, 105]
    cut = 30
    a, _, _ = _run(_bars(closes, 4.0))
    b, _, _ = _run(_bars(closes[:cut] + [30.0] * (len(closes) - cut), 4.0))
    assert [f for f in a if f["bar"] < cut] == [f for f in b if f["bar"] < cut]


# ── 3. Historical stress replay ────────────────────────────────────────────


def _snapshot(symbols):
    from data.robinhood_portfolio import AccountSnapshot, PortfolioPosition

    return AccountSnapshot(
        positions={
            s: PortfolioPosition(
                symbol=s, quantity=10.0, average_cost=100.0, current_price=100.0,
                market_value=1000.0, unrealized_pl=0.0, unrealized_pl_pct=0.0,
                dividends_received=0.0, name=s,
            )
            for s in symbols
        },
        buying_power=0.0, total_equity=1000.0 * len(symbols), total_dividends=0.0,
        fetched_at=datetime.now(timezone.utc),
    )


def _first_day_crash():
    """100 up to 2008-09-30, then 80 from the window's first session."""
    dates = pd.bdate_range("2008-09-15", "2008-11-28")
    return pd.Series(np.where(dates < "2008-10-01", 100.0, 80.0), index=dates)


def _seed_eod(symbol, close, variant="dividend-adjusted"):
    from data import eod_bar_store

    conn = eod_bar_store.get_store()._connect()
    try:
        conn.executemany(
            "INSERT INTO eod_bars (variant, symbol, date, close, fetched_at) VALUES (?, ?, ?, ?, ?)",
            [(variant, symbol, d.date().isoformat(), float(v), "x") for d, v in close.items()],
        )
        conn.execute(
            "INSERT INTO eod_coverage (variant, symbol, checked_through, last_bar, status, source, updated_at) "
            "VALUES (?, ?, '2008-12-31', '2008-11-28', 'ok', 'fmp', 'x')",
            (variant, symbol),
        )
    finally:
        conn.close()


def _stress(monkeypatch, symbols, get_bars):
    from investyo_mcp_server import run_stress_scenario_simulation

    monkeypatch.setattr(
        "data.robinhood_portfolio.fetch_account_snapshot", lambda *a, **k: _snapshot(symbols)
    )
    monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", get_bars)
    return run_stress_scenario_simulation("live", "OCT_2008")


def _final_return(res):
    match = re.search(r"Final Return: (-?\d+\.\d+)%", res)
    assert match, res
    return float(match.group(1))


def test_stress_reads_stored_eod_history_without_fetching(monkeypatch):
    from data import eod_bar_store

    def _no_fetch(*a, **k):
        raise AssertionError("the stress replay must never fetch")

    monkeypatch.setattr(eod_bar_store, "_fetch_eod_rows", _no_fetch)
    _seed_eod("AAA", _first_day_crash())
    # HistoricalStore cannot reach 2008.
    res = _stress(monkeypatch, ["AAA"], lambda self, symbol, **k: pd.DataFrame())
    assert _final_return(res) == pytest.approx(-20.0)


def test_stress_fallback_keeps_the_first_window_day(monkeypatch):
    frame = _first_day_crash().to_frame("Close")
    res = _stress(monkeypatch, ["AAA"], lambda self, symbol, **k: frame)
    assert _final_return(res) == pytest.approx(-20.0)


def test_stress_uncovered_symbol_stays_uncovered(monkeypatch):
    _seed_eod("AAA", _first_day_crash())
    _seed_eod("BBB", _first_day_crash())
    res = _stress(monkeypatch, ["AAA", "BBB", "CCC"], lambda self, symbol, **k: pd.DataFrame())
    assert "Excluded (no price history in window): CCC" in res, res


def test_stress_prefers_the_source_that_covers_the_window_start(monkeypatch):
    """Stored history starting mid-window would hide the first-day crash."""
    close = _first_day_crash()
    _seed_eod("AAA", close.iloc[len(close) // 2:])
    frame = close.to_frame("Close")
    res = _stress(monkeypatch, ["AAA"], lambda self, symbol, **k: frame)
    assert _final_return(res) == pytest.approx(-20.0)
