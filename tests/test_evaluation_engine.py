"""
tests/test_evaluation_engine.py
================================
Owning suite for ``evaluation_engine.py``. Pins the pure-analytics public
surfaces that had NO dedicated test file, complementing (not duplicating) the
already-existing scattered coverage.

Coverage:
  - EvaluationEngine.calculate_edge_ratio      (DataFrame-slice MFE/MAE/Edge/StdDev)
  - EvaluationEngine.calculate_excursion_metrics (long/short (mae, mfe) tuple, direct)
  - EvaluationEngine.calculate_realized_slippage (implementation shortfall)
  - EvaluationEngine.calculate_tail_dependency   (CoVaR proxy, beta floor)
  - EvaluationEngine.calculate_brinson_fachler   (Series path + DataFrame compat path)
  - EvaluationEngine.calculate_portfolio_heat    (direct)
  - EvaluationEngine.evaluate_portfolio          (portfolio-heat breach → "AVOID (HEAT LIMIT)")
  - _price_at_or_before                          (ascending fast path + descending/shuffled fallback)

No-fabricated-metrics contract (CONSTRAINT #4): insufficient/invalid inputs must
yield NaN (never a fabricated 0.0) for the excursion/edge surfaces — asserted below.

Existing files checked to avoid duplication (their surfaces are NOT re-tested here):
  - tests/test_calibration.py                    (calibration_curve + helpers)
  - tests/test_recommendation_tracking.py        (recommendation_tracking_report; two basic
                                                  _price_at_or_before smoke tests — the row-order
                                                  cases live in TestPriceAtOrBefore here)
  - tests/test_no_fabricated_metrics.py          (evaluate_portfolio default injection / CoVaR default)
  - tests/test_evaluate_portfolio_zero_positions.py (zero-position BF fallback)

``TestEvaluatePortfolioNoHistory``/``TestEvaluatePortfolioWithHistory`` below
were formerly their own one-test files (tests/test_evaluation_no_history.py,
tests/test_evaluation_with_history.py) sitting next to this owning suite;
folded in here as this file's docstring already promised to be the place
evaluate_portfolio() coverage lives, per the redundancy audit that found
them as pure file-count overhead (no coverage change).

Fully offline. Pure-math methods need no DB; the DB-touching evaluate_portfolio
tests reuse the verified redirect_class_to_memory_db() isolation pattern
(TestEvaluatePortfolioWithHistory needs the DB pre-seeded with a real trade
before evaluate_portfolio() constructs its own TransactionsStore, so it uses
a direct engine/Session handoff instead — see that class's docstring).
"""

from __future__ import annotations

import math
from datetime import datetime

import numpy as np
import pandas as pd
import pytest
import math
import transactions_store

from evaluation_engine import EvaluationEngine
from tests._db_isolation import redirect_class_to_memory_db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _engine() -> EvaluationEngine:
    return EvaluationEngine()


def _ohlc(index, highs, lows, closes) -> pd.DataFrame:
    return pd.DataFrame({"High": highs, "Low": lows, "Close": closes}, index=index)


def _patched_ee() -> EvaluationEngine:
    """EvaluationEngine whose evaluate_portfolio() reads an in-memory DB.

    evaluate_portfolio() constructs a TransactionsStore several frames deep with
    no override, so the redirect must wrap the CALL, not the constructor (the
    verified pattern from tests/test_evaluate_portfolio_zero_positions.py).
    """
    ee = EvaluationEngine()
    original = ee.evaluate_portfolio

    def _wrapped(*args, **kwargs):
        with redirect_class_to_memory_db(transactions_store.TransactionsStore):
            return original(*args, **kwargs)

    ee.evaluate_portfolio = _wrapped
    return ee


# ===========================================================================
# TestCalculateEdgeRatio
# ===========================================================================

class TestCalculateEdgeRatio:
    """calculate_edge_ratio slices a price history over the hold window and
    computes MFE, MAE (positive magnitude), Edge Ratio = MFE/MAE, and the
    hold-period return std dev."""

    def _history(self):
        idx = pd.date_range("2026-06-20", periods=5, freq="D")
        # entry=100: High peaks at 110 (+10%), Low troughs at 95 (-5%)
        return _ohlc(
            idx,
            highs=[100.0, 105.0, 110.0, 108.0, 104.0],
            lows=[100.0, 98.0, 95.0, 97.0, 101.0],
            closes=[100.0, 103.0, 107.0, 105.0, 103.0],
        )

    def test_known_mfe_mae_edge(self):
        eng = _engine()
        out = eng.calculate_edge_ratio(self._history(), 100.0, "2026-06-20", "2026-06-24")
        assert out["MFE"] == pytest.approx(0.10, abs=1e-9)
        assert out["MAE"] == pytest.approx(0.05, abs=1e-9)
        assert out["Edge Ratio"] == pytest.approx(2.0, abs=1e-9)

    def test_return_std_dev_computed(self):
        eng = _engine()
        out = eng.calculate_edge_ratio(self._history(), 100.0, "2026-06-20", "2026-06-24")
        expected = self._history()["Close"].pct_change().dropna().std()
        assert out["Return Std Dev"] == pytest.approx(float(expected), abs=1e-9)

    def test_empty_history_all_nan(self):
        eng = _engine()
        out = eng.calculate_edge_ratio(pd.DataFrame(), 100.0, "2026-06-20", "2026-06-24")
        for k in ("MFE", "MAE", "Edge Ratio", "Return Std Dev"):
            assert math.isnan(out[k])

    def test_none_history_all_nan(self):
        eng = _engine()
        out = eng.calculate_edge_ratio(None, 100.0, "2026-06-20", "2026-06-24")
        assert all(math.isnan(out[k]) for k in ("MFE", "MAE", "Edge Ratio", "Return Std Dev"))

    def test_no_overlap_window_yields_nan(self):
        eng = _engine()
        # Hold window is entirely before the available data → empty slice → NaN.
        out = eng.calculate_edge_ratio(self._history(), 100.0, "2020-01-01", "2020-01-05")
        assert math.isnan(out["MFE"])
        assert math.isnan(out["MAE"])
        assert math.isnan(out["Edge Ratio"])

    def test_entry_price_non_positive_yields_nan_mfe_mae(self):
        eng = _engine()
        out = eng.calculate_edge_ratio(self._history(), 0.0, "2026-06-20", "2026-06-24")
        assert math.isnan(out["MFE"])
        assert math.isnan(out["MAE"])

    def test_zero_mae_positive_mfe_gives_nan_edge_not_proxy(self):
        """MAE=0, MFE=0.12: there is no finite MFE/MAE ratio -> NaN, never the
        old mfe/1e-6 proxy (which reported 120,000)."""
        eng = _engine()
        idx = pd.date_range("2026-06-20", periods=3, freq="D")
        hist = _ohlc(idx, highs=[110.0, 112.0, 111.0], lows=[100.0, 101.0, 100.5],
                     closes=[105.0, 108.0, 107.0])
        out = eng.calculate_edge_ratio(hist, 100.0, "2026-06-20", "2026-06-22")
        assert out["MFE"] == pytest.approx(0.12, abs=1e-12)
        assert out["MAE"] == pytest.approx(0.0, abs=1e-12)
        assert math.isnan(out["Edge Ratio"])

    def test_float_noise_mae_gives_nan_edge(self):
        """MAE of ~1.4e-16 (float noise) is below the 1e-12 guard -> NaN, not ~1e14."""
        eng = _engine()
        idx = pd.date_range("2026-06-20", periods=2, freq="D")
        entry = 0.1 + 0.2  # 0.30000000000000004
        hist = _ohlc(idx, highs=[0.36, 0.33], lows=[0.3, 0.31], closes=[0.33, 0.32])
        out = eng.calculate_edge_ratio(hist, entry, "2026-06-20", "2026-06-21")
        assert 0.0 < out["MAE"] < 1e-12
        assert math.isnan(out["Edge Ratio"])

    def test_zero_mae_zero_mfe_gives_nan_edge(self):
        eng = _engine()
        idx = pd.date_range("2026-06-20", periods=2, freq="D")
        # Flat at entry: no favorable and no adverse move -> ratio undefined (NaN, not 0.0).
        hist = _ohlc(idx, highs=[100.0, 100.0], lows=[100.0, 100.0], closes=[100.0, 100.0])
        out = eng.calculate_edge_ratio(hist, 100.0, "2026-06-20", "2026-06-21")
        assert out["MFE"] == pytest.approx(0.0, abs=1e-12)
        assert out["MAE"] == pytest.approx(0.0, abs=1e-12)
        assert math.isnan(out["Edge Ratio"])

    def test_nan_entry_price_gives_nan_everything_excursion(self):
        eng = _engine()
        out = eng.calculate_edge_ratio(self._history(), float("nan"), "2026-06-20", "2026-06-24")
        assert math.isnan(out["MFE"]) and math.isnan(out["MAE"])
        assert math.isnan(out["Edge Ratio"])  # never 0.0

    def test_edge_ratio_helper_guards(self):
        f = EvaluationEngine._edge_ratio_from
        assert f(0.10, 0.05) == pytest.approx(2.0)
        assert math.isnan(f(0.05, 0.0))
        assert math.isnan(f(0.05, 1.4e-16))
        assert math.isnan(f(float("nan"), 0.05))
        assert math.isnan(f(0.05, float("nan")))
        assert math.isnan(f(None, 0.05))

    def test_single_bar_hold_std_dev_nan(self):
        eng = _engine()
        idx = pd.date_range("2026-06-20", periods=1, freq="D")
        hist = _ohlc(idx, highs=[110.0], lows=[95.0], closes=[105.0])
        out = eng.calculate_edge_ratio(hist, 100.0, "2026-06-20", "2026-06-20")
        # < 2 returns -> std dev is unmeasurable: NaN, not a placeholder 0.0.
        assert math.isnan(out["Return Std Dev"])
        assert out["MFE"] == pytest.approx(0.10) and out["MAE"] == pytest.approx(0.05)

    # -- hold window: daily bars sliced by calendar day, entry..exit inclusive --

    def test_entry_day_bar_included_with_intraday_entry_timestamp(self):
        """Entry at 14:30 on 06-20: the midnight-stamped 06-20 bar (Low 90)
        must be in the window. The old exact-timestamp slice dropped it."""
        eng = _engine()
        idx = pd.date_range("2026-06-20", periods=3, freq="D")
        hist = _ohlc(idx, highs=[101.0, 104.0, 103.0], lows=[90.0, 99.0, 98.0],
                     closes=[100.0, 102.0, 101.0])
        out = eng.calculate_edge_ratio(hist, 100.0, "2026-06-20 14:30:00", "2026-06-22 15:00:00")
        assert out["MAE"] == pytest.approx(0.10, abs=1e-12)  # entry-day Low 90
        assert out["MFE"] == pytest.approx(0.04, abs=1e-12)

    def test_no_bar_after_exit_day_is_used(self):
        """A spike on the day AFTER the exit day must never enter the window."""
        eng = _engine()
        idx = pd.date_range("2026-06-20", periods=4, freq="D")
        hist = _ohlc(idx, highs=[101.0, 104.0, 103.0, 200.0], lows=[99.0, 98.0, 97.0, 50.0],
                     closes=[100.0, 102.0, 101.0, 150.0])
        out = eng.calculate_edge_ratio(hist, 100.0, "2026-06-20 14:30:00", "2026-06-22 15:00:00")
        assert out["MFE"] == pytest.approx(0.04, abs=1e-12)
        assert out["MAE"] == pytest.approx(0.03, abs=1e-12)

    def test_same_day_round_trip_produces_a_record(self, monkeypatch):
        """Entry 14:30 and exit 19:00 on the same day used to slice empty
        (NaN everything); now the day's bar is used and a record is logged."""
        payloads = self._logged_payloads(monkeypatch)
        eng = _engine()
        idx = pd.date_range("2026-06-19", periods=3, freq="D")
        hist = _ohlc(idx, highs=[150.0, 103.0, 150.0], lows=[50.0, 98.0, 50.0],
                     closes=[100.0, 101.0, 100.0])
        out = eng.calculate_edge_ratio(hist, 100.0, "2026-06-20 14:30:00",
                                       "2026-06-20 19:00:00", symbol="ABC")
        assert out["MFE"] == pytest.approx(0.03, abs=1e-12)
        assert out["MAE"] == pytest.approx(0.02, abs=1e-12)
        assert out["Edge Ratio"] == pytest.approx(1.5, abs=1e-12)
        assert math.isnan(out["Return Std Dev"])  # one bar -> no returns
        (p,) = payloads()
        assert p["entry_date"] == p["exit_date"] == "2026-06-20"
        assert p["bars"] == "daily" and p["std_dev_returns"] is None

    def test_intraday_history_is_sliced_on_exact_timestamps(self):
        eng = _engine()
        idx = pd.date_range("2026-06-20 09:00", periods=6, freq="h")
        hist = _ohlc(idx, highs=[200.0, 101.0, 102.0, 103.0, 101.0, 200.0],
                     lows=[10.0, 99.0, 98.0, 99.0, 99.5, 10.0],
                     closes=[100.0] * 6)
        out = eng.calculate_edge_ratio(hist, 100.0, "2026-06-20 10:00", "2026-06-20 13:00")
        assert out["MFE"] == pytest.approx(0.03, abs=1e-12)
        assert out["MAE"] == pytest.approx(0.02, abs=1e-12)

    # -- side-aware MFE/MAE --

    def test_short_side_swaps_mfe_and_mae(self):
        """Short at 100, High 110 / Low 95: favorable is the drop (5%), adverse
        the rise (10%) -> MFE 0.05, MAE 0.10, edge 0.5 (long gives 0.10/0.05/2.0)."""
        eng = _engine()
        for side in ("short", "SELL"):
            out = eng.calculate_edge_ratio(self._history(), 100.0, "2026-06-20",
                                           "2026-06-24", side=side)
            assert out["MFE"] == pytest.approx(0.05, abs=1e-12)
            assert out["MAE"] == pytest.approx(0.10, abs=1e-12)
            assert out["Edge Ratio"] == pytest.approx(0.5, abs=1e-12)

    def test_long_side_aliases_match_default(self):
        eng = _engine()
        base = eng.calculate_edge_ratio(self._history(), 100.0, "2026-06-20", "2026-06-24")
        for side in ("long", "BUY", None):
            out = eng.calculate_edge_ratio(self._history(), 100.0, "2026-06-20",
                                           "2026-06-24", side=side)
            assert out["MFE"] == base["MFE"] and out["MAE"] == base["MAE"]

    def test_unrecognized_side_gives_nan_not_a_guess(self):
        eng = _engine()
        out = eng.calculate_edge_ratio(self._history(), 100.0, "2026-06-20", "2026-06-24",
                                       side="sideways")
        assert math.isnan(out["MFE"]) and math.isnan(out["MAE"])
        assert math.isnan(out["Edge Ratio"])

    def test_short_side_is_logged(self, monkeypatch):
        payloads = self._logged_payloads(monkeypatch)
        _engine().calculate_edge_ratio(self._history(), 100.0, "2026-06-20", "2026-06-24",
                                       symbol="X", side="short")
        (p,) = payloads()
        assert p["side"] == "short" and p["mfe"] == pytest.approx(0.05)

    def test_tz_aware_index_is_handled(self):
        eng = _engine()
        # A tz-aware index must be converted to naive before slicing (UTC needs
        # no tzdata and still exercises the ``index.tz is not None`` branch).
        idx = pd.date_range("2026-06-20", periods=3, freq="D", tz="UTC")
        hist = _ohlc(idx, highs=[110.0, 112.0, 108.0], lows=[95.0, 96.0, 99.0],
                     closes=[105.0, 108.0, 104.0])
        out = eng.calculate_edge_ratio(hist, 100.0, "2026-06-20", "2026-06-22")
        assert out["MFE"] == pytest.approx(0.12, abs=1e-9)
        assert out["MAE"] == pytest.approx(0.05, abs=1e-9)

    @staticmethod
    def _logged_payloads(monkeypatch):
        import json as _json

        import evaluation_engine as ee_mod

        captured = []

        class _Tel:
            def info(self, msg, *a, **k):
                captured.append(msg)

            def warning(self, *a, **k):
                pass

            def debug(self, *a, **k):
                pass

        monkeypatch.setattr(ee_mod, "telemetry", _Tel())

        def payloads():
            out = []
            for m in captured:
                try:
                    d = _json.loads(m)
                except (TypeError, ValueError):
                    continue
                if isinstance(d, dict) and d.get("metric") == "post_trade_evaluation":
                    out.append(d)
            return out
        return payloads

    def test_log_payload_carries_the_symbol(self, monkeypatch):
        """observability/trade_postmortem.py joins MFE/MAE on the logged symbol;
        logging it changes no metric."""
        payloads = self._logged_payloads(monkeypatch)
        out = _engine().calculate_edge_ratio(self._history(), 100.0, "2026-06-20",
                                             "2026-06-24", symbol="aapl")
        (p,) = payloads()
        assert p["symbol"] == "AAPL"
        assert p["mfe"] == pytest.approx(out["MFE"]) and p["mae"] == pytest.approx(out["MAE"])
        assert p["entry_date"] == "2026-06-20" and p["exit_date"] == "2026-06-24"

    def test_log_payload_symbol_is_null_when_not_passed(self, monkeypatch):
        payloads = self._logged_payloads(monkeypatch)
        _engine().calculate_edge_ratio(self._history(), 100.0, "2026-06-20", "2026-06-24")
        (p,) = payloads()
        assert p["symbol"] is None


# ===========================================================================
# TestCalculateEdgeRatioIntradayOptIn -- Phase-1 audit item B2
# ===========================================================================

class TestCalculateEdgeRatioIntradayOptIn:
    """settings.EXCURSION_INTRADAY_ENABLED (default False) gates an optional
    hourly-bar excursion fetch. Off by default and only engaged when BOTH the
    setting is True AND the caller supplies symbol + intraday_provider; any
    failure degrades to the existing daily history_df path."""

    def _daily_history(self):
        idx = pd.date_range("2026-06-20", periods=5, freq="D")
        return _ohlc(
            idx,
            highs=[100.0, 105.0, 110.0, 108.0, 104.0],
            lows=[100.0, 98.0, 95.0, 97.0, 101.0],
            closes=[100.0, 103.0, 107.0, 105.0, 103.0],
        )

    def _hourly_history_with_wider_extremes(self):
        # Same calendar window as _daily_history but with a same-day spike
        # that daily bars would never resolve (intraday High 120 / Low 90).
        idx = pd.date_range("2026-06-20 09:00", periods=10, freq="h")
        return _ohlc(
            idx,
            highs=[100.0, 120.0, 115.0, 110.0, 108.0, 106.0, 105.0, 104.0, 103.0, 102.0],
            lows=[100.0, 99.0, 98.0, 97.0, 96.0, 90.0, 95.0, 96.0, 97.0, 98.0],
            closes=[100.0, 110.0, 105.0, 103.0, 102.0, 98.0, 100.0, 101.0, 100.5, 100.0],
        )

    def test_setting_disabled_ignores_symbol_and_provider(self, monkeypatch):
        """Default False: even if a caller passes symbol/intraday_provider,
        the daily history_df result must be unchanged and the provider must
        never be called."""
        from unittest.mock import MagicMock
        from settings import settings as live_settings
        monkeypatch.setattr(live_settings, "EXCURSION_INTRADAY_ENABLED", False, raising=False)

        eng = _engine()
        mock_provider = MagicMock()
        out = eng.calculate_edge_ratio(
            self._daily_history(), 100.0, "2026-06-20", "2026-06-24",
            symbol="AAPL", intraday_provider=mock_provider,
        )
        assert out["MFE"] == pytest.approx(0.10, abs=1e-9)
        assert out["MAE"] == pytest.approx(0.05, abs=1e-9)
        mock_provider.get_intraday_bars.assert_not_called()

    def test_missing_symbol_or_provider_never_calls_fetch(self, monkeypatch):
        """Even with the setting True, omitting symbol or intraday_provider
        must keep the pre-existing daily-only path (both are required)."""
        from settings import settings as live_settings
        monkeypatch.setattr(live_settings, "EXCURSION_INTRADAY_ENABLED", True, raising=False)

        eng = _engine()
        out = eng.calculate_edge_ratio(
            self._daily_history(), 100.0, "2026-06-20", "2026-06-24",
        )
        assert out["MFE"] == pytest.approx(0.10, abs=1e-9)
        assert out["MAE"] == pytest.approx(0.05, abs=1e-9)

    def test_enabled_with_provider_uses_hourly_extremes(self, monkeypatch):
        """When enabled and the provider returns real hourly bars, MFE/MAE
        must reflect the finer intraday extremes, not the coarser daily
        High/Low."""
        from unittest.mock import MagicMock
        from settings import settings as live_settings
        monkeypatch.setattr(live_settings, "EXCURSION_INTRADAY_ENABLED", True, raising=False)

        eng = _engine()
        mock_provider = MagicMock()
        mock_provider.get_intraday_bars.return_value = self._hourly_history_with_wider_extremes()

        out = eng.calculate_edge_ratio(
            self._daily_history(), 100.0, "2026-06-20", "2026-06-24",
            symbol="AAPL", intraday_provider=mock_provider,
        )
        # Hourly fixture's High=120/Low=90 vs entry=100 -> MFE=0.20, MAE=0.10
        # (daily fixture alone would give 0.10 / 0.05 -- proves hourly path engaged).
        assert out["MFE"] == pytest.approx(0.20, abs=1e-9)
        assert out["MAE"] == pytest.approx(0.10, abs=1e-9)
        mock_provider.get_intraday_bars.assert_called_once()
        _, call_kwargs = mock_provider.get_intraday_bars.call_args
        assert call_kwargs.get("interval") == "1h"

    def test_enabled_but_provider_raises_falls_back_to_daily(self, monkeypatch):
        from unittest.mock import MagicMock
        from settings import settings as live_settings
        monkeypatch.setattr(live_settings, "EXCURSION_INTRADAY_ENABLED", True, raising=False)

        eng = _engine()
        mock_provider = MagicMock()
        mock_provider.get_intraday_bars.side_effect = RuntimeError("provider down")

        out = eng.calculate_edge_ratio(
            self._daily_history(), 100.0, "2026-06-20", "2026-06-24",
            symbol="AAPL", intraday_provider=mock_provider,
        )
        # Never raises; degrades to the exact daily-bar result.
        assert out["MFE"] == pytest.approx(0.10, abs=1e-9)
        assert out["MAE"] == pytest.approx(0.05, abs=1e-9)

    def test_enabled_but_provider_returns_empty_falls_back_to_daily(self, monkeypatch):
        from unittest.mock import MagicMock
        from settings import settings as live_settings
        monkeypatch.setattr(live_settings, "EXCURSION_INTRADAY_ENABLED", True, raising=False)

        eng = _engine()
        mock_provider = MagicMock()
        mock_provider.get_intraday_bars.return_value = pd.DataFrame()

        out = eng.calculate_edge_ratio(
            self._daily_history(), 100.0, "2026-06-20", "2026-06-24",
            symbol="AAPL", intraday_provider=mock_provider,
        )
        assert out["MFE"] == pytest.approx(0.10, abs=1e-9)
        assert out["MAE"] == pytest.approx(0.05, abs=1e-9)


# ===========================================================================
# TestExcursionMetrics
# ===========================================================================

class TestExcursionMetrics:
    """calculate_excursion_metrics returns (mae, mfe) as POSITIVE magnitudes."""

    def test_long_position(self):
        eng = _engine()
        mae, mfe = eng.calculate_excursion_metrics(100.0, 110.0, 95.0, "long")
        assert mae == pytest.approx(0.05, abs=1e-9)
        assert mfe == pytest.approx(0.10, abs=1e-9)

    def test_short_position_inverts(self):
        eng = _engine()
        # short: adverse = price rising (high), favorable = price falling (low)
        mae, mfe = eng.calculate_excursion_metrics(100.0, 110.0, 95.0, "short")
        assert mae == pytest.approx(0.10, abs=1e-9)
        assert mfe == pytest.approx(0.05, abs=1e-9)

    def test_return_order_is_mae_then_mfe(self):
        eng = _engine()
        result = eng.calculate_excursion_metrics(100.0, 120.0, 90.0, "long")
        assert result == (pytest.approx(0.10, abs=1e-9), pytest.approx(0.20, abs=1e-9))

    def test_invalid_entry_price_zero(self):
        eng = _engine()
        result = eng.calculate_excursion_metrics(0.0, 110.0, 95.0, "long")
        assert math.isnan(result[0])
        assert math.isnan(result[1])

    def test_invalid_entry_price_nan(self):
        eng = _engine()
        result = eng.calculate_excursion_metrics(float("nan"), 110.0, 95.0, "long")
        assert math.isnan(result[0])
        assert math.isnan(result[1])

    def test_no_adverse_move_clamps_mae_to_zero(self):
        eng = _engine()
        # long, low never below entry → mae = 0.0 (clamped, not negative)
        mae, mfe = eng.calculate_excursion_metrics(100.0, 110.0, 101.0, "long")
        assert mae == 0.0
        assert mfe == pytest.approx(0.10, abs=1e-9)

    def test_values_rounded_to_four_places(self):
        eng = _engine()
        mae, mfe = eng.calculate_excursion_metrics(100.0, 100.123456, 99.876543, "long")
        assert mae == round(mae, 4)
        assert mfe == round(mfe, 4)


# ===========================================================================
# TestRealizedSlippage
# ===========================================================================

class TestRealizedSlippage:
    """calculate_realized_slippage = (entry - expected)/expected (implementation shortfall)."""

    def test_paid_more_is_positive_drag(self):
        eng = _engine()
        # paid 102, expected 100 → +0.02
        assert eng.calculate_realized_slippage(102.0, 100.0) == pytest.approx(0.02, abs=1e-9)

    def test_paid_less_is_negative(self):
        eng = _engine()
        assert eng.calculate_realized_slippage(98.0, 100.0) == pytest.approx(-0.02, abs=1e-9)

    def test_nan_entry_returns_nan(self):
        eng = _engine()
        assert math.isnan(eng.calculate_realized_slippage(float("nan"), 100.0))

    def test_nan_expected_returns_nan(self):
        eng = _engine()
        assert math.isnan(eng.calculate_realized_slippage(100.0, float("nan")))

    def test_non_positive_expected_returns_nan(self):
        eng = _engine()
        assert math.isnan(eng.calculate_realized_slippage(100.0, 0.0))
        assert math.isnan(eng.calculate_realized_slippage(100.0, -5.0))

    def test_rounded_to_four_places(self):
        eng = _engine()
        result = eng.calculate_realized_slippage(100.123456, 100.0)
        assert result == round(result, 4)


# ===========================================================================
# TestTailDependency
# ===========================================================================

class TestTailDependency:
    """calculate_tail_dependency (CoVaR proxy) = |VaR| * max(beta, 0)."""

    def test_known_covar(self):
        eng = _engine()
        # |-0.05| * 1.2 = 0.06
        assert eng.calculate_tail_dependency(-0.05, 1.2) == pytest.approx(0.06, abs=1e-9)

    def test_negative_beta_floored_to_zero(self):
        eng = _engine()
        # hedge asset (beta<0) → 0 systemic tail drag
        assert eng.calculate_tail_dependency(-0.10, -0.5) == 0.0

    def test_nan_var_returns_nan(self):
        eng = _engine()
        assert math.isnan(eng.calculate_tail_dependency(float("nan"), 1.2))

    def test_nan_beta_returns_nan(self):
        eng = _engine()
        assert math.isnan(eng.calculate_tail_dependency(-0.05, float("nan")))

    def test_positive_var_uses_absolute_value(self):
        eng = _engine()
        assert eng.calculate_tail_dependency(0.05, 2.0) == pytest.approx(0.10, abs=1e-9)

    def test_rounded_to_four_places(self):
        eng = _engine()
        result = eng.calculate_tail_dependency(-0.123456, 1.111111)
        assert result == round(result, 4)


# ===========================================================================
# TestBrinsonFachler
# ===========================================================================

class TestBrinsonFachler:
    """calculate_brinson_fachler: Series path returns a per-sector DataFrame;
    the DataFrame path routes to the compat handler returning an aggregate dict."""

    def test_series_path_returns_bf_dataframe(self):
        eng = _engine()
        sectors = ["Tech", "Energy"]
        w_p = pd.Series([0.6, 0.4], index=sectors)
        w_b = pd.Series([0.5, 0.5], index=sectors)
        r_p = pd.Series([0.08, 0.03], index=sectors)
        r_b = pd.Series([0.05, 0.02], index=sectors)
        out = eng.calculate_brinson_fachler(w_p, w_b, r_p, r_b)
        assert isinstance(out, pd.DataFrame)
        assert list(out.columns) == ["BF_Allocation", "BF_Selection", "BF_Interaction"]
        assert list(out.index) == sectors

    def test_series_path_known_arithmetic(self):
        eng = _engine()
        sectors = ["Tech", "Energy"]
        w_p = pd.Series([0.6, 0.4], index=sectors)
        w_b = pd.Series([0.5, 0.5], index=sectors)
        r_p = pd.Series([0.08, 0.03], index=sectors)
        r_b = pd.Series([0.05, 0.02], index=sectors)
        out = eng.calculate_brinson_fachler(w_p, w_b, r_p, r_b)
        # R_total_b = 0.5*0.05 + 0.5*0.02 = 0.035
        # Alloc Tech = (0.6-0.5)*(0.05-0.035) = 0.1*0.015 = 0.0015
        # Select Tech = 0.5*(0.08-0.05) = 0.015
        # Interaction Tech = (0.6-0.5)*(0.08-0.05) = 0.1*0.03 = 0.003
        assert out.loc["Tech", "BF_Allocation"] == pytest.approx(0.0015, abs=1e-9)
        assert out.loc["Tech", "BF_Selection"] == pytest.approx(0.015, abs=1e-9)
        assert out.loc["Tech", "BF_Interaction"] == pytest.approx(0.003, abs=1e-9)

    def test_series_path_interaction_effect_sums_to_active_return(self):
        """Regression guard for the missing-interaction-effect bug: the
        array-input branch previously omitted BF_Interaction entirely, which
        broke the fundamental Brinson-Fachler identity (Allocation +
        Selection + Interaction == Active Return) whenever both weight AND
        return differ between portfolio and benchmark for a sector. The
        DataFrame/compat path already has an equivalent identity test
        (test_dataframe_path_attribution_sum_matches_active_return below);
        this brings the array-input path to parity."""
        eng = _engine()
        sectors = ["Tech", "Energy"]
        w_p = pd.Series([0.6, 0.4], index=sectors)
        w_b = pd.Series([0.5, 0.5], index=sectors)
        r_p = pd.Series([0.08, 0.03], index=sectors)
        r_b = pd.Series([0.05, 0.02], index=sectors)
        out = eng.calculate_brinson_fachler(w_p, w_b, r_p, r_b)

        active_return = float((w_p * r_p).sum() - (w_b * r_b).sum())
        attribution_sum = float(
            (out["BF_Allocation"] + out["BF_Selection"] + out["BF_Interaction"]).sum()
        )
        assert attribution_sum == pytest.approx(active_return, abs=1e-9)
        assert active_return == pytest.approx(0.025, abs=1e-9)
        assert attribution_sum == pytest.approx(0.025, abs=1e-9)

    def test_dataframe_path_returns_aggregate_dict(self):
        eng = _engine()
        port = pd.DataFrame({
            "sector": ["Tech", "Energy"],
            "portfolio_weight": [0.6, 0.4],
            "portfolio_return": [0.08, 0.03],
        })
        bench = pd.DataFrame({
            "sector": ["Tech", "Energy"],
            "benchmark_weight": [0.5, 0.5],
            "benchmark_return": [0.05, 0.02],
        })
        out = eng.calculate_brinson_fachler(port, bench)
        assert isinstance(out, dict)
        for key in ("Portfolio Return", "Benchmark Return", "Active Return",
                    "Allocation Effect", "Selection Effect", "Interaction Effect",
                    "Attribution Sum", "Sector Details"):
            assert key in out

    def test_dataframe_path_attribution_sum_matches_active_return(self):
        eng = _engine()
        port = pd.DataFrame({
            "sector": ["Tech", "Energy"],
            "portfolio_weight": [0.6, 0.4],
            "portfolio_return": [0.08, 0.03],
        })
        bench = pd.DataFrame({
            "sector": ["Tech", "Energy"],
            "benchmark_weight": [0.5, 0.5],
            "benchmark_return": [0.05, 0.02],
        })
        out = eng.calculate_brinson_fachler(port, bench)
        # Fundamental attribution identity: sum of effects == active return.
        assert out["Attribution Sum"] == pytest.approx(out["Active Return"], abs=1e-6)

    def test_dataframe_path_missing_column_dead_letters_to_zero_dict(self):
        eng = _engine()
        # Missing the return column entirely → ValueError caught → zeros dict.
        port = pd.DataFrame({"sector": ["Tech"], "portfolio_weight": [1.0]})
        bench = pd.DataFrame({"sector": ["Tech"], "benchmark_weight": [1.0],
                              "benchmark_return": [0.05]})
        out = eng.calculate_brinson_fachler(port, bench)
        assert out["Active Return"] == 0.0
        assert out["Sector Details"] == {}


# ===========================================================================
# TestPortfolioHeat
# ===========================================================================

class TestPortfolioHeat:
    """calculate_portfolio_heat = Σ(position_size * stop_loss_pct) / account_equity.

    The denominator was Σ position_size until 2026-11, which made heat the
    value-weighted average VaR of the held names; MAX_PORTFOLIO_HEAT is a
    fraction of ACCOUNT equity (execution/risk_gate.py's order-time heat
    check divides by account equity too)."""

    def test_known_heat(self):
        eng = _engine()
        df = pd.DataFrame({
            "position_size": [10000.0, 10000.0],
            "stop_loss_pct": [0.05, 0.03],
        })
        # (10000*0.05 + 10000*0.03) / 100000 equity = 800/100000 = 0.008
        # (the old Σ|position_size| denominator gave 800/20000 = 0.04).
        assert eng.calculate_portfolio_heat(df, account_equity=100_000.0) == pytest.approx(0.008, abs=1e-9)

    def test_small_position_in_large_account_is_tiny_heat(self):
        # The reported bug: $100k account, one $2k position at 7% VaR.
        # Correct heat = 2000*0.07/100000 = 140/100000 = 0.0014 (0.14%), not
        # 0.07 (which halted every BUY against the 6% limit).
        eng = _engine()
        df = pd.DataFrame({"position_size": [2000.0, 0.0], "stop_loss_pct": [0.07, 0.30]})
        assert eng.calculate_portfolio_heat(df, account_equity=100_000.0) == pytest.approx(0.0014, abs=1e-12)

    @pytest.mark.parametrize("equity", [None, 0.0, -1.0, float("nan"), float("inf")])
    def test_unknown_or_non_positive_equity_with_holdings_is_nan(self, equity):
        eng = _engine()
        df = pd.DataFrame({"position_size": [2000.0], "stop_loss_pct": [0.07]})
        assert math.isnan(eng.calculate_portfolio_heat(df, account_equity=equity))

    def test_no_holdings_is_zero_even_without_equity(self):
        eng = _engine()
        df = pd.DataFrame({"position_size": [0.0, 0.0], "stop_loss_pct": [0.05, 0.03]})
        assert eng.calculate_portfolio_heat(df) == 0.0

    def test_missing_position_size_column_returns_nan(self):
        eng = _engine()
        df = pd.DataFrame({"stop_loss_pct": [0.05]})
        assert math.isnan(eng.calculate_portfolio_heat(df))

    def test_missing_stop_loss_column_returns_nan(self):
        eng = _engine()
        df = pd.DataFrame({"position_size": [10000.0]})
        assert math.isnan(eng.calculate_portfolio_heat(df))

    def test_zero_total_capital_returns_zero(self):
        """Genuinely zero capital deployed (watchlist-only/no holdings) is a
        measured "no open risk", not missing data -- matches the sibling
        BF_Allocation/BF_Selection/BF_Interaction convention for this same
        zero-positions scenario (tests/test_evaluate_portfolio_zero_positions.py),
        unlike the missing-column/exception branches, which stay NaN."""
        eng = _engine()
        df = pd.DataFrame({"position_size": [0.0, 0.0], "stop_loss_pct": [0.05, 0.03]})
        assert eng.calculate_portfolio_heat(df) == 0.0

    def test_rounded_to_four_places(self):
        eng = _engine()
        df = pd.DataFrame({"position_size": [3333.0], "stop_loss_pct": [0.0777]})
        result = eng.calculate_portfolio_heat(df, account_equity=10_000.0)
        assert result == round(result, 4)


# ===========================================================================
# TestPortfolioHeatBreach (evaluate_portfolio systemic-halt path)
# ===========================================================================

class TestPortfolioHeatBreach:
    """When Portfolio_Heat exceeds max_portfolio_heat, evaluate_portfolio must
    rewrite BUY / STRONG BUY Action Signals to 'AVOID (HEAT LIMIT)'."""

    # Account equity $30,000 = the three $10k positions, so heat =
    # Σ(10000 x stop) / 30000 = the stop itself: 0.20 → breach, 0.02 → none.
    EQUITY = 30_000.0

    def _df(self):
        # stop_loss_pct 0.20 → heat = 6000/30000 = 0.20 (> 0.06) → breach.
        return pd.DataFrame({
            "Symbol": ["AAPL", "MSFT", "XOM"],
            "sector": ["Technology", "Technology", "Energy"],
            "position_size": [10000.0, 10000.0, 10000.0],
            "stop_loss_pct": [0.20, 0.20, 0.20],
            "Relative_Strength": [0.05, 0.03, 0.02],
            "Action Signal": ["BUY", "STRONG BUY", "HOLD"],
        })

    def test_breach_rewrites_buy_signals(self):
        ee = _patched_ee()
        result = ee.evaluate_portfolio(self._df(), account_equity=self.EQUITY)
        signals = dict(zip(result["Symbol"], result["Action Signal"]))
        assert signals["AAPL"] == "AVOID (HEAT LIMIT)"
        assert signals["MSFT"] == "AVOID (HEAT LIMIT)"

    def test_breach_also_rewrites_the_pre_macro_action(self):
        # PAPER_PIPELINE_SKIP_REGIME_GATES trades Action_Signal_Pre_Macro on
        # paper; the heat halt must reach it too (a kill-switch HOLD whose
        # pre-macro action was BUY becomes AVOID, so the paper path keeps HOLD).
        ee = _patched_ee()
        df = self._df()
        df["Action Signal"] = ["HOLD", "STRONG BUY", "HOLD"]
        df["Action_Signal_Pre_Macro"] = ["BUY", "STRONG BUY", "HOLD"]
        result = ee.evaluate_portfolio(df, account_equity=self.EQUITY)
        assert result["Action Signal"].tolist() == ["HOLD", "AVOID (HEAT LIMIT)", "HOLD"]
        assert result["Action_Signal_Pre_Macro"].tolist() == [
            "AVOID (HEAT LIMIT)", "AVOID (HEAT LIMIT)", "HOLD",
        ]

    def test_same_book_in_a_large_account_does_not_breach(self):
        # 6000 / 1,000,000 = 0.006 < 0.06: the held VaR is small relative to
        # the account, so no halt (the old formula halted on 0.20 here).
        ee = _patched_ee()
        result = ee.evaluate_portfolio(self._df(), account_equity=1_000_000.0)
        assert result["Portfolio_Heat"].iloc[0] == pytest.approx(0.006, abs=1e-12)
        assert result["Action Signal"].tolist() == ["BUY", "STRONG BUY", "HOLD"]

    def test_breach_leaves_non_buy_signals_untouched(self):
        ee = _patched_ee()
        result = ee.evaluate_portfolio(self._df(), account_equity=self.EQUITY)
        signals = dict(zip(result["Symbol"], result["Action Signal"]))
        assert signals["XOM"] == "HOLD"

    def test_no_breach_preserves_buy_signals(self):
        ee = _patched_ee()
        df = self._df()
        df["stop_loss_pct"] = [0.02, 0.02, 0.02]  # heat = 600/30000 = 0.02 < 0.06 → no breach
        result = ee.evaluate_portfolio(df, account_equity=self.EQUITY)
        signals = dict(zip(result["Symbol"], result["Action Signal"]))
        assert signals["AAPL"] == "BUY"
        assert signals["MSFT"] == "STRONG BUY"

    def test_portfolio_heat_column_reflects_breach_value(self):
        ee = _patched_ee()
        result = ee.evaluate_portfolio(self._df(), account_equity=self.EQUITY)
        assert (result["Portfolio_Heat"] > 0.06).all()


# ===========================================================================
# TestEvaluatePortfolioMalformedSymbol
# ===========================================================================

class TestEvaluatePortfolioMalformedSymbol:
    """Regression pin for a code-review finding: the batch trade-history
    lookup inside evaluate_portfolio() must degrade a NaN/non-string Symbol
    to "no history" rather than raising AttributeError out of the whole
    call -- one malformed row must never abort the run."""

    def _df(self):
        return pd.DataFrame({
            "Symbol": ["AAPL", float("nan")],
            "sector": ["Technology", "Technology"],
            "position_size": [10000.0, 10000.0],
            "stop_loss_pct": [0.02, 0.02],
            "Relative_Strength": [0.05, 0.02],
            "Action Signal": ["BUY", "HOLD"],
            "Price": [180.0, 50.0],
        })

    def test_nan_symbol_row_does_not_raise(self):
        ee = _patched_ee()
        result = ee.evaluate_portfolio(self._df())
        assert len(result) == 2

    def test_nan_symbol_row_gets_nan_mae_mfe(self):
        ee = _patched_ee()
        result = ee.evaluate_portfolio(self._df())
        nan_row = result[result["Symbol"].isna()]
        assert len(nan_row) == 1
        assert math.isnan(nan_row.iloc[0]["MAE"])
        assert math.isnan(nan_row.iloc[0]["MFE"])

    def test_other_rows_still_processed_normally(self):
        ee = _patched_ee()
        result = ee.evaluate_portfolio(self._df())
        aapl_row = result[result["Symbol"] == "AAPL"]
        assert len(aapl_row) == 1


# ===========================================================================
# TestEvaluatePortfolioNoHistory
# ===========================================================================
# Formerly tests/test_evaluation_no_history.py. Uses this file's own
# _patched_ee() helper (a fresh, genuinely EMPTY in-memory TransactionsStore
# per construction) rather than that file's original hand-rolled
# __init__ monkeypatch -- same isolation guarantee, less duplicated plumbing.

class TestEvaluatePortfolioNoHistory:
    def test_no_history_returns_nan(self):
        ee = _patched_ee()
        test_df = pd.DataFrame({
            "Symbol": ["XYZ"],
            "sector": ["Technology"],
            "position_size": [10000.0],
            "stop_loss_pct": [0.05],
            "Relative_Strength": [0.0],
        })
        benchmark_df = pd.DataFrame({
            "sector": ["Technology"],
            "weight": [1.0],
            "return": [0.02],
        })

        processed_df = ee.evaluate_portfolio(test_df, benchmark_df)

        # MAE, MFE, and Edge Ratio are all NaN due to no real trade history.
        assert np.isnan(processed_df.iloc[0]["MAE"])
        assert np.isnan(processed_df.iloc[0]["MFE"])
        assert np.isnan(processed_df.iloc[0]["Edge Ratio"])

    def test_never_fabricates_from_single_bar_high_low(self):
        """A row carrying scalar Entry_Price/High/Low but no real
        TransactionsStore trade must still yield NaN MAE/MFE/Edge Ratio -- a
        single day's High/Low is not a genuine intra-trade excursion path
        (CONSTRAINT #4: never fabricate a plausible-looking value in place
        of NaN when the real computation's inputs aren't available)."""
        ee = _patched_ee()
        test_df = pd.DataFrame({
            "Symbol": ["XYZ"],
            "sector": ["Technology"],
            "position_size": [10000.0],
            "stop_loss_pct": [0.05],
            "Relative_Strength": [0.0],
            "Entry_Price": [100.0],
            "High": [160.0],
            "Low": [90.0],
        })
        benchmark_df = pd.DataFrame({
            "sector": ["Technology"],
            "weight": [1.0],
            "return": [0.02],
        })

        processed_df = ee.evaluate_portfolio(test_df, benchmark_df)

        assert np.isnan(processed_df.iloc[0]["MAE"])
        assert np.isnan(processed_df.iloc[0]["MFE"])
        assert np.isnan(processed_df.iloc[0]["Edge Ratio"])


# ===========================================================================
# TestEvaluatePortfolioWithHistory
# ===========================================================================
# Formerly tests/test_evaluation_with_history.py. Needs the DB pre-seeded
# with a real trade BEFORE evaluate_portfolio() constructs its own
# TransactionsStore several frames deep, so redirect_class_to_memory_db()
# (which forces a fresh, empty :memory: DB per construction) doesn't fit --
# each :memory: connection is its own isolated database. Instead this class
# points the constructor directly at the already-seeded store's engine/
# Session, mirroring the original file's own pattern.

class TestEvaluatePortfolioWithHistory:
    def test_computes_excursions_from_real_trade_history(self):
        store = transactions_store.TransactionsStore(db_url="sqlite:///:memory:")

        entry_ts = datetime(2026, 6, 20, 9, 30, 0)
        store.record_trade(
            symbol="AAPL",
            side="long",
            entry_ts=entry_ts,
            entry_price=100.0,
            shares=50.0,
        )

        original_store_init = transactions_store.TransactionsStore.__init__

        try:
            def mock_init(self, db_url=None, *, readonly=False, **kwargs):
                # Point every TransactionsStore() construction inside this
                # block at the same prepared, write-capable in-memory
                # engine regardless of db_url/readonly passed.
                self.engine = store.engine
                self.Session = store.Session
            transactions_store.TransactionsStore.__init__ = mock_init

            # High reaches 110 (+10%), Low drops to 95 (-5%) over the hold period.
            date_range = pd.date_range(start="2026-06-20", end="2026-06-24", freq="D")
            mock_history = pd.DataFrame({
                "High": [100.0, 105.0, 110.0, 108.0, 104.0],
                "Low": [100.0, 98.0, 95.0, 97.0, 101.0],
                "Close": [100.0, 103.0, 107.0, 105.0, 103.0],
            }, index=date_range)
            mock_history.index = mock_history.index.tz_localize(None)
            data_provider = {"AAPL": mock_history}

            ee = EvaluationEngine()
            test_df = pd.DataFrame({
                "Symbol": ["AAPL"],
                "sector": ["Technology"],
                "position_size": [5000.0],
                "stop_loss_pct": [0.05],
                "Relative_Strength": [0.0],
            })
            benchmark_df = pd.DataFrame({
                "sector": ["Technology"],
                "weight": [1.0],
                "return": [0.02],
            })

            processed_df = ee.evaluate_portfolio(test_df, benchmark_df, data_provider=data_provider)

            # MAE: low of 95 -> (100 - 95)/100 = 0.05 (positive magnitude)
            # MFE: high of 110 -> (110 - 100)/100 = 0.10
            # Edge Ratio: MFE / MAE = 0.10 / 0.05 = 2.0
            assert math.isclose(processed_df.iloc[0]["MAE"], 0.05, abs_tol=1e-3)
            assert math.isclose(processed_df.iloc[0]["MFE"], 0.10, abs_tol=1e-3)
            assert math.isclose(processed_df.iloc[0]["Edge Ratio"], 2.0, abs_tol=1e-3)
        finally:
            transactions_store.TransactionsStore.__init__ = original_store_init

    @staticmethod
    def _run(side, highs, lows, entry_ts=datetime(2026, 6, 20, 14, 30, 0)):
        store = transactions_store.TransactionsStore(db_url="sqlite:///:memory:")
        store.record_trade(symbol="AAPL", side=side, entry_ts=entry_ts,
                           entry_price=100.0, shares=50.0)
        original_store_init = transactions_store.TransactionsStore.__init__

        def mock_init(self, db_url=None, *, readonly=False, **kwargs):
            self.engine = store.engine
            self.Session = store.Session
        try:
            transactions_store.TransactionsStore.__init__ = mock_init
            idx = pd.date_range(start="2026-06-20", periods=len(highs), freq="D")
            hist = pd.DataFrame({"High": highs, "Low": lows,
                                 "Close": [100.0] * len(highs)}, index=idx)
            test_df = pd.DataFrame({"Symbol": ["AAPL"], "position_size": [5000.0],
                                    "stop_loss_pct": [0.05]})
            return EvaluationEngine().evaluate_portfolio(
                test_df, pd.DataFrame(), data_provider={"AAPL": hist}).iloc[0]
        finally:
            transactions_store.TransactionsStore.__init__ = original_store_init

    def test_short_trade_excursion_is_side_aware(self):
        row = self._run("short", [100.0, 110.0, 104.0], [100.0, 95.0, 99.0])
        assert math.isclose(row["MFE"], 0.05, abs_tol=1e-9)
        assert math.isclose(row["MAE"], 0.10, abs_tol=1e-9)
        assert math.isclose(row["Edge Ratio"], 0.5, abs_tol=1e-9)

    def test_zero_mae_gives_nan_edge_not_proxy(self):
        row = self._run("long", [100.0, 110.0, 104.0], [100.0, 101.0, 102.0])
        assert math.isclose(row["MFE"], 0.10, abs_tol=1e-9)
        assert row["MAE"] == 0.0
        assert math.isnan(row["Edge Ratio"])

    def test_entry_day_bar_included_for_intraday_entry(self):
        # Entry 14:30 on 06-20; that day's bar has the only Low below entry.
        row = self._run("long", [101.0, 103.0, 102.0], [92.0, 99.0, 98.0])
        assert math.isclose(row["MAE"], 0.08, abs_tol=1e-9)


# ===========================================================================
# TestPriceAtOrBefore — evaluation_engine._price_at_or_before
# ===========================================================================


class TestPriceAtOrBefore:
    """The Close at or before a target date, whatever the index's row order.

    It feeds ``recommendation_tracking_report``'s model entry/exit prices. The
    fast path (ascending index) uses ``searchsorted``; any other order takes the
    fallback, which until 2026-11-25 returned ``subset["Close"].iloc[-1]`` — the
    last row in ROW order. On a descending index that is the OLDEST bar at/before
    the target, so the "entry price" silently became the first bar of the
    history. A shuffled index got the right answer only by luck.
    """

    # Business days Mon 2026-01-05 .. Fri 2026-01-16, closing 100..109.
    _DATES = pd.date_range("2026-01-05", "2026-01-16", freq="B")
    _CLOSES = [float(100 + i) for i in range(10)]

    def _ascending(self) -> pd.DataFrame:
        return pd.DataFrame({"Close": self._CLOSES}, index=self._DATES)

    def test_ascending_fast_path_returns_latest_close(self):
        from evaluation_engine import _price_at_or_before
        # Sat 2026-01-10 -> Fri 2026-01-09's close.
        assert _price_at_or_before(self._ascending(), datetime(2026, 1, 10)) == 104.0

    def test_unsorted_descending_path_returns_latest_close(self):
        from evaluation_engine import _price_at_or_before
        bars = self._ascending().iloc[::-1]
        assert not bars.index.is_monotonic_increasing  # really the fallback
        # The bug returned 100.0 (the oldest bar) here.
        assert _price_at_or_before(bars, datetime(2026, 1, 10)) == 104.0

    @pytest.mark.parametrize("seed", [0, 1, 2, 3, 4])
    def test_shuffled_index_matches_ascending_for_every_target(self, seed):
        from evaluation_engine import _price_at_or_before
        asc = self._ascending()
        shuffled = asc.sample(frac=1.0, random_state=seed)
        if shuffled.index.is_monotonic_increasing:  # pragma: no cover
            pytest.skip("permutation happened to be sorted")
        for target in pd.date_range("2026-01-05", "2026-01-20", freq="D"):
            expected = _price_at_or_before(asc, target.to_pydatetime())
            got = _price_at_or_before(shuffled, target.to_pydatetime())
            assert got == expected, f"seed={seed} target={target.date()}"

    def test_intraday_target_on_a_bar_date_includes_that_bar(self):
        from evaluation_engine import _price_at_or_before
        # The target is normalized to midnight, so 15:30 on Wed 01-07 still
        # includes 01-07's bar on both paths.
        target = datetime(2026, 1, 7, 15, 30)
        assert _price_at_or_before(self._ascending(), target) == 102.0
        assert _price_at_or_before(self._ascending().iloc[::-1], target) == 102.0

    @pytest.mark.parametrize("reverse", [False, True])
    def test_target_before_first_bar_is_nan_not_zero(self, reverse):
        from evaluation_engine import _price_at_or_before
        bars = self._ascending()
        if reverse:
            bars = bars.iloc[::-1]
        # CONSTRAINT #4: no bar at/before the target is NaN, never 0.0.
        assert math.isnan(_price_at_or_before(bars, datetime(2026, 1, 2)))

    @pytest.mark.parametrize("bars", [None, pd.DataFrame()])
    def test_empty_or_missing_bars_is_nan(self, bars):
        from evaluation_engine import _price_at_or_before
        assert math.isnan(_price_at_or_before(bars, datetime(2026, 1, 10)))
