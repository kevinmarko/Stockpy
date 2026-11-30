"""
tests/test_evaluation_engine_excursion_tz.py
============================================
Hold-window alignment and excursion-rounding regressions for
``evaluation_engine.EvaluationEngine`` (2026-11-17 review follow-up):

  1. ``evaluate_portfolio``'s Edge Ratio is computed from UNROUNDED MAE/MFE
     (it used ``calculate_excursion_metrics``' 4-dp values, so MAE < 0.00005
     became 0 -> NaN and MAE 0.00006 -> 0.0001), and it agrees with
     ``calculate_edge_ratio``.
  2. Trade timestamps map to the America/New_York session date when slicing
     daily bars: a 20:30 ET fill (00:30 UTC next day) keeps its entry-day bar.
  3. ``evaluate_portfolio`` and ``calculate_edge_ratio`` share ONE alignment
     helper, so tz-aware ET intraday history + a UTC entry give identical
     MFE/MAE/Edge Ratio on both paths.
  4. Daily bars stamped at a non-midnight time (05:00 UTC = NY midnight,
     16:00 close) are detected as daily and sliced by session date.

Fully offline; evaluate_portfolio gets an injected duck-typed store (no DB).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from evaluation_engine import EvaluationEngine


def _ohlc(index, highs, lows, closes=None) -> pd.DataFrame:
    if closes is None:
        closes = [100.0] * len(highs)
    return pd.DataFrame({"High": highs, "Low": lows, "Close": closes}, index=index)


class _OneTradeStore:
    """Duck-typed TransactionsStore exposing the one method evaluate_portfolio reads."""

    def __init__(self, symbol, side, entry_ts, exit_ts, entry_price):
        self._df = pd.DataFrame([{
            "entry_ts": entry_ts,
            "exit_ts": exit_ts,
            "entry_price": entry_price,
            "exit_price": entry_price,
            "shares": 1.0,
            "side": side,
            "strategy": "main_pipeline",
            "notes": None,
            "conviction": np.nan,
        }])
        self._symbol = symbol

    def get_trade_histories_batch(self, symbols):
        return {self._symbol: self._df.copy()} if self._symbol in symbols else {}


def _portfolio_row(ee, history, side, entry_ts, exit_ts, entry_price, symbol="ABC"):
    store = _OneTradeStore(symbol, side, entry_ts, exit_ts, entry_price)
    df = pd.DataFrame([{"Symbol": symbol, "Price": entry_price, "position_size": 1000.0}])
    out = ee.evaluate_portfolio(df, data_provider={symbol: history}, transactions_store=store)
    return out.iloc[0]


def _same(a, b):
    if isinstance(a, float) and math.isnan(a):
        return isinstance(b, float) and math.isnan(b)
    return a == pytest.approx(b, abs=1e-12, rel=1e-12)


# ---------------------------------------------------------------------------
# 1. Rounding: both paths use unrounded excursions
# ---------------------------------------------------------------------------

class TestUnroundedEdgeRatio:
    @pytest.mark.parametrize("low, mae_expected", [(99.996, 0.00004), (99.994, 0.00006)])
    def test_small_mae_both_paths_agree(self, low, mae_expected):
        ee = EvaluationEngine()
        idx = pd.date_range("2026-06-22", periods=3, freq="D")
        hist = _ohlc(idx, highs=[100.5, 100.2, 100.1], lows=[low, 100.0, 100.0])
        er = ee.calculate_edge_ratio(hist, 100.0, "2026-06-22 14:30", "2026-06-24 15:00",
                                     side="long")
        row = _portfolio_row(ee, hist, "long", pd.Timestamp("2026-06-22 14:30"),
                             pd.Timestamp("2026-06-24 15:00"), 100.0)

        assert er["MAE"] == pytest.approx(mae_expected, rel=1e-6)
        assert er["MFE"] == pytest.approx(0.005, rel=1e-9)
        assert er["Edge Ratio"] == pytest.approx(0.005 / mae_expected, rel=1e-6)
        # evaluate_portfolio: identical, never the 4-dp rounded 0.0 / 0.0001.
        assert _same(float(row["MAE"]), er["MAE"])
        assert _same(float(row["MFE"]), er["MFE"])
        assert _same(float(row["Edge Ratio"]), er["Edge Ratio"])
        assert not math.isnan(float(row["Edge Ratio"]))

    def test_public_excursion_metrics_keep_rounding(self):
        mae, mfe = EvaluationEngine().calculate_excursion_metrics(100.0, 100.5, 99.996, "long")
        assert mae == 0.0 and mfe == 0.005

    def test_unrounded_helper_nan_on_bad_input(self):
        f = EvaluationEngine._excursions
        assert all(math.isnan(v) for v in f(0.0, 110.0, 90.0, "long"))
        assert all(math.isnan(v) for v in f(100.0, float("nan"), 90.0, "long"))
        assert all(math.isnan(v) for v in f(100.0, 110.0, 90.0, None))
        assert f(100.0, 110.0, 95.0, "short") == pytest.approx((0.10, 0.05))


# ---------------------------------------------------------------------------
# 2. Daily bars keyed by the New York session date
# ---------------------------------------------------------------------------

class TestExchangeDateAlignment:
    def _hist(self):
        idx = pd.date_range("2026-06-22", periods=4, freq="D")
        # 06-22 Low 90 (entry day), 06-25 spike (after exit day, never used).
        return _ohlc(idx, highs=[101.0, 104.0, 103.0, 300.0], lows=[90.0, 99.0, 98.0, 10.0])

    def test_2030_et_aware_entry_keeps_entry_day_bar(self):
        ee = EvaluationEngine()
        entry = pd.Timestamp("2026-06-22 20:30", tz="America/New_York")  # 00:30 UTC 06-23
        exit_ = pd.Timestamp("2026-06-24 15:00", tz="America/New_York")
        out = ee.calculate_edge_ratio(self._hist(), 100.0, entry, exit_)
        assert out["MAE"] == pytest.approx(0.10, abs=1e-12)  # 06-22 Low 90
        assert out["MFE"] == pytest.approx(0.04, abs=1e-12)

    def test_naive_utc_entry_maps_to_ny_date(self):
        # Naive = UTC: 2026-06-23 00:30 is 20:30 ET on 06-22.
        out = EvaluationEngine().calculate_edge_ratio(
            self._hist(), 100.0, "2026-06-23 00:30", "2026-06-24 19:00")
        assert out["MAE"] == pytest.approx(0.10, abs=1e-12)

    def test_date_only_inputs_keep_their_date(self):
        out = EvaluationEngine().calculate_edge_ratio(
            self._hist(), 100.0, "2026-06-23", "2026-06-24")
        assert out["MAE"] == pytest.approx(0.02, abs=1e-12)  # 06-23..06-24 only
        assert out["MFE"] == pytest.approx(0.04, abs=1e-12)

    def test_evaluate_portfolio_matches_for_2030_et_entry(self):
        ee = EvaluationEngine()
        entry = pd.Timestamp("2026-06-22 20:30", tz="America/New_York")
        exit_ = pd.Timestamp("2026-06-24 15:00", tz="America/New_York")
        er = ee.calculate_edge_ratio(self._hist(), 100.0, entry, exit_, side="long")
        row = _portfolio_row(ee, self._hist(), "long", entry, exit_, 100.0)
        for k in ("MAE", "MFE", "Edge Ratio"):
            assert _same(float(row[k]), er[k])


# ---------------------------------------------------------------------------
# 4. Non-midnight daily stamps detected as daily
# ---------------------------------------------------------------------------

class TestNonMidnightDailyBars:
    @pytest.mark.parametrize("start", ["2026-06-19 05:00", "2026-06-19 16:00"])
    def test_naive_daily_same_day_round_trip_non_empty(self, start):
        idx = pd.date_range(start, periods=3, freq="D")
        hist = _ohlc(idx, highs=[150.0, 103.0, 150.0], lows=[50.0, 98.0, 50.0])
        out = EvaluationEngine().calculate_edge_ratio(
            hist, 100.0, "2026-06-20 14:30", "2026-06-20 19:00")
        assert out["MFE"] == pytest.approx(0.03, abs=1e-12)
        assert out["MAE"] == pytest.approx(0.02, abs=1e-12)
        assert out["Edge Ratio"] == pytest.approx(1.5, abs=1e-12)

    def test_aware_ny_midnight_bars_in_utc(self):
        # NY-midnight daily bars expressed in UTC (04:00 UTC in June).
        idx = pd.date_range("2026-06-19", periods=3, freq="D",
                            tz="America/New_York").tz_convert("UTC")
        hist = _ohlc(idx, highs=[150.0, 103.0, 150.0], lows=[50.0, 98.0, 50.0])
        out = EvaluationEngine().calculate_edge_ratio(
            hist, 100.0, "2026-06-20 14:30", "2026-06-20 19:00")
        assert out["MFE"] == pytest.approx(0.03, abs=1e-12)
        assert out["MAE"] == pytest.approx(0.02, abs=1e-12)

    def test_entry_day_bar_kept_and_no_bar_after_exit_day(self):
        idx = pd.date_range("2026-06-20 05:00", periods=4, freq="D")
        hist = _ohlc(idx, highs=[101.0, 104.0, 103.0, 200.0], lows=[90.0, 99.0, 98.0, 50.0])
        out = EvaluationEngine().calculate_edge_ratio(
            hist, 100.0, "2026-06-20 14:30", "2026-06-22 15:00")
        assert out["MAE"] == pytest.approx(0.10, abs=1e-12)
        assert out["MFE"] == pytest.approx(0.04, abs=1e-12)

    def test_daily_detection_with_weekend_gaps(self):
        idx = pd.bdate_range("2026-06-15 05:00", periods=10)
        assert EvaluationEngine._is_daily_index(idx)
        hourly = pd.date_range("2026-06-15 13:30", periods=10, freq="h")
        assert not EvaluationEngine._is_daily_index(hourly)
        assert not EvaluationEngine._is_daily_index(pd.DatetimeIndex([]))


# ---------------------------------------------------------------------------
# 3. Shared alignment: ET-aware intraday history + UTC entry
# ---------------------------------------------------------------------------

class TestPathParityIntraday:
    def test_et_intraday_history_utc_entry_identical(self):
        ee = EvaluationEngine()
        # Hourly bars 09:00..16:00 ET on 06-22 (13:00..20:00 UTC).
        idx = pd.date_range("2026-06-22 09:00", periods=8, freq="h", tz="America/New_York")
        hist = _ohlc(idx,
                     highs=[300.0, 101.0, 102.0, 106.0, 101.0, 103.0, 101.0, 300.0],
                     lows=[10.0, 99.0, 97.0, 99.0, 98.0, 99.0, 99.5, 10.0])
        # 10:00 ET .. 15:00 ET expressed in UTC.
        entry = pd.Timestamp("2026-06-22 14:00", tz="UTC")
        exit_ = pd.Timestamp("2026-06-22 19:00", tz="UTC")
        er = ee.calculate_edge_ratio(hist, 100.0, entry, exit_, side="long")
        assert er["MFE"] == pytest.approx(0.06, abs=1e-12)
        assert er["MAE"] == pytest.approx(0.03, abs=1e-12)
        assert er["Edge Ratio"] == pytest.approx(2.0, abs=1e-12)

        row = _portfolio_row(ee, hist, "long", entry, exit_, 100.0)
        for k in ("MAE", "MFE", "Edge Ratio"):
            assert _same(float(row[k]), er[k])

        # Naive-UTC ledger stamps give the same answer on both paths.
        row_naive = _portfolio_row(ee, hist, "long", entry.tz_localize(None),
                                   exit_.tz_localize(None), 100.0)
        for k in ("MAE", "MFE", "Edge Ratio"):
            assert _same(float(row_naive[k]), er[k])

    def test_short_side_parity(self):
        ee = EvaluationEngine()
        idx = pd.date_range("2026-06-22", periods=3, freq="D")
        hist = _ohlc(idx, highs=[110.0, 104.0, 103.0], lows=[95.0, 99.0, 98.0])
        er = ee.calculate_edge_ratio(hist, 100.0, "2026-06-22 14:30", "2026-06-24 15:00",
                                     side="SELL")
        row = _portfolio_row(ee, hist, "short", pd.Timestamp("2026-06-22 14:30"),
                             pd.Timestamp("2026-06-24 15:00"), 100.0)
        for k in ("MAE", "MFE", "Edge Ratio"):
            assert _same(float(row[k]), er[k])


class TestTradeSideNormalization:
    def test_blank_side_is_unrecognized_not_long(self):
        f = EvaluationEngine._normalize_trade_side
        assert f(None) == "long"
        assert f("") is None and f("   ") is None
        assert f(" Buy ") == "long" and f("SELL_SHORT") == "short"
        assert f("sideways") is None
