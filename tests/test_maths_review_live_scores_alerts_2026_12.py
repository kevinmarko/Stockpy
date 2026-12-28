"""Maths review 2026-12: sector label, short-history momentum, watch-state gaps."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from processing_engine import ProcessingEngine
from signals.macro_regime import MacroRegimeSignal
from watch_engine import SymbolWatchState, WatchRule, evaluate_watch_rules, load_watch_state


# ── 1. Defensive sector label ────────────────────────────────────────────────

@pytest.mark.parametrize("sector", ["Consumer Defensive", "Consumer Staples"])
@pytest.mark.parametrize("regime", ["RECESSION", "CREDIT EVENT"])
def test_staples_get_defensive_premium_under_both_vendor_labels(sector, regime):
    context = SimpleNamespace(macro=SimpleNamespace(market_regime=regime, killSwitch=False))
    out = MacroRegimeSignal().compute(pd.Series({"sector": sector}), context)
    base = -15.0 if regime == "RECESSION" else -25.0
    assert out.score == pytest.approx((base + 10.0) / 45.0)
    assert "Defensive sector premium" in out.explanation


# ── 2. Momentum minimums per measure ─────────────────────────────────────────

def _bars(n: int, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100.0 * np.cumprod(1.0 + rng.normal(0.0005, 0.01, n))
    return pd.DataFrame({"Close": close}, index=pd.date_range("2024-01-01", periods=n, freq="B"))


def _momentum(df: pd.DataFrame) -> pd.DataFrame:
    return ProcessingEngine.calculate_momentum_metrics(None, df.copy())


@pytest.mark.parametrize("column,first_bars", [
    ("Realized_Vol_60D", 62),
    ("ROC_6M", 128),
    ("ROC_12M", 254),
    ("Momentum_Vol_Scaled", 254),
])
def test_each_measure_starts_at_its_own_window(column, first_bars):
    assert np.isnan(_momentum(_bars(first_bars - 1))[column].iloc[-1])
    assert np.isfinite(_momentum(_bars(first_bars))[column].iloc[-1])


@pytest.mark.parametrize("n", [253, 254, 400])
def test_long_history_values_are_unchanged(n):
    df = _bars(n)
    out = _momentum(df)
    close = df["Close"]
    vol = close.pct_change().shift(1).rolling(window=60).std() * np.sqrt(252)
    roc_12m = close.shift(1) / close.shift(253) - 1.0
    pd.testing.assert_series_equal(out["ROC_12M"], roc_12m, check_names=False, check_exact=True)
    pd.testing.assert_series_equal(
        out["ROC_6M"], close.shift(1) / close.shift(127) - 1.0, check_names=False, check_exact=True)
    pd.testing.assert_series_equal(out["Realized_Vol_60D"], vol, check_names=False, check_exact=True)


def test_short_history_momentum_is_lookahead_free():
    df = _bars(200)
    base = _momentum(df)
    mutated = df.copy()
    mutated.iloc[170:, 0] *= 3.0
    after = _momentum(mutated)
    cols = ["ROC_6M", "Realized_Vol_60D", "ROC_12M", "Momentum_Vol_Scaled"]
    assert np.isfinite(base["ROC_6M"].iloc[170])
    assert np.isfinite(base["Realized_Vol_60D"].iloc[170])
    # Row t reads closes up to t-1, so row 170 is still untouched.
    pd.testing.assert_frame_equal(after[cols].iloc[:171], base[cols].iloc[:171], check_exact=True)


# ── 3. Watch state across a gap ──────────────────────────────────────────────

ACTION = WatchRule(symbol="*", alert_on="action_change")
ABOVE = WatchRule(symbol="*", alert_on="conviction_above", threshold=0.8)


def _rec(symbol="AAPL", action="BUY", conviction=0.9):
    return SimpleNamespace(symbol=symbol, action=action, conviction=conviction,
                           suggested_position_pct=0.01, rationale="")


def test_action_change_across_a_missed_cycle_still_alerts():
    _, state = evaluate_watch_rules([ACTION], [_rec(action="BUY")], {})
    _, state = evaluate_watch_rules([ACTION], [_rec("MSFT")], state)
    alerts, _ = evaluate_watch_rules([ACTION], [_rec(action="SELL")], state)
    assert [a.trigger_detail for a in alerts] == ["BUY → SELL"]


def test_sustained_conviction_does_not_realert_after_a_gap():
    first, state = evaluate_watch_rules([ABOVE], [_rec()], {})
    assert len(first) == 1
    gap, state = evaluate_watch_rules([ABOVE], [], state)
    assert gap == []
    again, _ = evaluate_watch_rules([ABOVE], [_rec()], state)
    assert again == []


def test_carried_state_keeps_the_date_last_seen_without_rules():
    seen = SymbolWatchState(action="BUY", conviction=0.9, timestamp="2026-12-21T18:00:00+00:00")
    _, state = evaluate_watch_rules(
        [], [], {"AAPL": seen}, now=datetime(2026, 12, 23, 18, tzinfo=timezone.utc))
    assert state["AAPL"] == seen


@pytest.mark.parametrize("now,kept", [
    # Last seen Mon 2026-12-21. Sessions after it: 22, 23, 24, 28, 29 (25 is a holiday).
    (datetime(2026, 12, 29, 20, tzinfo=timezone.utc), True),
    (datetime(2026, 12, 30, 15, tzinfo=timezone.utc), False),
])
def test_absent_symbol_is_forgotten_after_five_trading_days(now, kept):
    seen = SymbolWatchState(action="BUY", conviction=0.9, timestamp="2026-12-21T18:00:00+00:00")
    _, state = evaluate_watch_rules([ACTION], [], {"AAPL": seen}, now=now)
    assert ("AAPL" in state) is kept
    alerts, _ = evaluate_watch_rules([ACTION], [_rec(action="SELL")], state, now=now)
    assert len(alerts) == (1 if kept else 0)


@pytest.mark.parametrize("stamp", [None, "", "not-a-date"])
def test_undated_state_file_loads_and_starts_its_clock(tmp_path, stamp):
    import json

    entry = {"action": "BUY", "conviction": 0.9}
    if stamp is not None:
        entry["timestamp"] = stamp
    path = tmp_path / "watch_state.json"
    path.write_text(json.dumps({"AAPL": entry}))
    now = datetime(2026, 12, 21, 18, tzinfo=timezone.utc)
    _, state = evaluate_watch_rules([ACTION], [], load_watch_state(path), now=now)
    assert state["AAPL"].timestamp == now.isoformat()
    _, later = evaluate_watch_rules([ACTION], [], state, now=now + timedelta(days=30))
    assert later == {}


def test_unknown_trading_calendar_forgets_the_absent_symbol(monkeypatch):
    import shared.market_hours as market_hours

    monkeypatch.setattr(market_hours, "nyse_session_after", lambda d, n: None)
    seen = SymbolWatchState(action="BUY", timestamp=datetime.now(timezone.utc).isoformat())
    _, state = evaluate_watch_rules([ACTION], [], {"AAPL": seen})
    assert state == {}
