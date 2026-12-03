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

Coverage extension (2026-11-25, 43% -> 85%), the classes at the end of this file:
  - scoring_edge_ratios / _shrink_edge_ratio     (skip rules, shrinkage, lookahead perturbation)
  - calculate_equity_curve_metrics               (independent Sharpe/MaxDD/CAGR/Calmar math)
  - _maybe_fetch_intraday_hold_period            (opt-in hourly bars, degrade-to-None paths)
  - evaluate_portfolio                           (batched provider, BF, CoVaR, broker fallback)
  - edge branches only of calibration_curve / recommendation_tracking_report
    (read failures, open trades, prewarm fallback) -- their main behavior stays
    in the files below. The _price_at_or_before row-order bug this work found
    was fixed in #1372; its tests are TestPriceAtOrBefore below.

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

    @pytest.fixture(autouse=True)
    def _clock_just_after_the_trade(self, monkeypatch):
        """FMP PR 4: an entry older than the vendor's 30-day hourly window is
        never fetched, so the bar store's clock seam is pinned to the day
        after these 2026-06 trades (the hourly window still reaches them)."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from data import historical_store

        monkeypatch.setattr(
            historical_store, "_now_et",
            lambda: datetime(2026, 6, 25, 12, 0, tzinfo=ZoneInfo("America/New_York")),
        )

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
        # FMP PR 4 review: one bar before the entry and one after the exit
        # (both outside the hold, so they never move the extremes) make the
        # frame span the hold, as a real entry..today answer does; a frame
        # that does not is neither used nor stored.
        idx = pd.DatetimeIndex(
            [pd.Timestamp("2026-06-19 15:00")]
            + list(pd.date_range("2026-06-20 09:00", periods=10, freq="h"))
            + [pd.Timestamp("2026-06-25 14:00")]
        )
        return _ohlc(
            idx,
            highs=[100.0, 100.0, 120.0, 115.0, 110.0, 108.0, 106.0, 105.0, 104.0, 103.0, 102.0, 100.0],
            lows=[100.0, 100.0, 99.0, 98.0, 97.0, 96.0, 90.0, 95.0, 96.0, 97.0, 98.0, 100.0],
            closes=[100.0, 100.0, 110.0, 105.0, 103.0, 102.0, 98.0, 100.0, 101.0, 100.5, 100.0, 100.0],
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

    def test_breach_rewrites_the_robinhood_advice_of_halted_rows(self):
        """Batch review 13 (br005): evaluate_security wrote 'Accumulate more'
        from the pre-halt BUY; after the heat halt rewrites the signal to
        AVOID, the advice must not still say accumulate."""
        ee = _patched_ee()
        df = self._df()
        df["Robinhood Advice"] = [
            "Accumulate more. Current position up 5.00% (adj. for divs).",
            "No current position. Follow system signal for entry.",
            "Maintain existing 10 shares. Up 2.00%.",
        ]
        result = ee.evaluate_portfolio(df, account_equity=self.EQUITY)
        advice = dict(zip(result["Symbol"], result["Robinhood Advice"]))
        assert "Accumulate" not in advice["AAPL"] and "heat limit" in advice["AAPL"]
        assert advice["MSFT"] == "No current position. Entry halted by the portfolio heat limit."
        assert advice["XOM"] == "Maintain existing 10 shares. Up 2.00%."  # HOLD row untouched

    def test_no_breach_leaves_the_robinhood_advice(self):
        ee = _patched_ee()
        df = self._df()
        df["stop_loss_pct"] = [0.02, 0.02, 0.02]
        df["Robinhood Advice"] = ["Accumulate more. x", "N/A", "N/A"]
        result = ee.evaluate_portfolio(df, account_equity=self.EQUITY)
        assert result["Robinhood Advice"].tolist() == ["Accumulate more. x", "N/A", "N/A"]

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
            strategy="main_pipeline",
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
                           entry_price=100.0, shares=50.0, strategy="main_pipeline")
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


# ===========================================================================
# Coverage extension (2026-11-25, cloud credit buildout T2): module-level
# surfaces and evaluate_portfolio branches the classes above never reached.
# Every expected value is computed independently in the test (plain pandas /
# numpy over the same bars), never by calling the engine helper under test.
# ===========================================================================

from datetime import date

from evaluation_engine import (
    MIN_SNAPSHOTS_FOR_STATS,
    _shrink_edge_ratio,
    calculate_equity_curve_metrics,
    calibration_curve,
    recommendation_tracking_report,
    scoring_edge_ratios,
)


def _daily_bars(n: int = 30, start: str = "2026-03-02", base: float = 100.0,
                step: float = 1.0) -> pd.DataFrame:
    """Business-day bars at naive midnight; High/Low are Close +/- 2%."""
    idx = pd.bdate_range(start, periods=n)
    close = base + step * np.arange(n, dtype=float)
    return pd.DataFrame(
        {"Open": close, "High": close * 1.02, "Low": close * 0.98, "Close": close},
        index=idx,
    )


def _day(bars: pd.DataFrame, i: int) -> str:
    return bars.index[i].strftime("%Y-%m-%d")


def _trade(bars, i, j, *, symbol="AAPL", side="long", entry_price=None):
    """A closed trade entering at bar i's Close and exiting on bar j's date."""
    px = float(bars["Close"].iloc[i]) if entry_price is None else entry_price
    return {"symbol": symbol, "side": side, "entry_ts": _day(bars, i),
            "entry_price": px, "exit_ts": _day(bars, j)}


def _trades_df(rows) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["symbol", "side", "entry_ts", "entry_price", "exit_ts"])


def _ref_excursion(bars, i, j, entry, side="long"):
    """Independent (mae, mfe) over bars i..j inclusive."""
    hold = bars.iloc[i:j + 1]
    up = (hold["High"].max() - entry) / entry
    down = (entry - hold["Low"].min()) / entry
    if side == "long":
        return max(0.0, down), max(0.0, up)
    return max(0.0, up), max(0.0, down)


def _ref_ratio(bars, spans, side="long", prior=0):
    maes, mfes = [], []
    for i, j in spans:
        mae, mfe = _ref_excursion(bars, i, j, float(bars["Close"].iloc[i]), side)
        maes.append(mae)
        mfes.append(mfe)
    r = float(np.mean(mfes)) / float(np.mean(maes))
    n = len(spans)
    return (n * r + prior) / (n + prior) if prior else r


class TestShrinkEdgeRatio:
    def test_zero_prior_returns_ratio_unchanged(self):
        assert _shrink_edge_ratio(2.5, 10, 0) == 2.5

    def test_shrinks_toward_one(self):
        assert math.isclose(_shrink_edge_ratio(3.0, 10, 10), (30.0 + 10.0) / 20.0)

    def test_nan_stays_nan_never_zero(self):
        assert math.isnan(_shrink_edge_ratio(float("nan"), 10, 10))

    def test_non_positive_n_returns_ratio(self):
        assert _shrink_edge_ratio(2.0, 0, 10) == 2.0

    def test_negative_prior_clamped_to_zero(self):
        assert _shrink_edge_ratio(2.0, 5, -3) == 2.0


class TestScoringEdgeRatios:
    SPANS = ((0, 3), (5, 8), (10, 14))

    def _run(self, rows, bars, **kw):
        kw.setdefault("min_trades", 3)
        kw.setdefault("prior_trades", 0)
        return scoring_edge_ratios(_trades_df(rows), {"AAPL": bars}, **kw)

    # -- bad / empty input -> {} (never a fabricated value) -------------------
    @pytest.mark.parametrize("trades", [None, pd.DataFrame(), "not a frame"])
    def test_no_trades_returns_empty(self, trades):
        assert scoring_edge_ratios(trades, {"AAPL": _daily_bars()}) == {}

    def test_no_bars_returns_empty(self):
        bars = _daily_bars()
        assert scoring_edge_ratios(_trades_df([_trade(bars, 0, 3)]), {}) == {}
        assert scoring_edge_ratios(_trades_df([_trade(bars, 0, 3)]), None) == {}

    def test_missing_required_columns_returns_empty(self):
        df = pd.DataFrame({"symbol": ["AAPL"], "entry_ts": ["2026-03-02"]})
        assert scoring_edge_ratios(df, {"AAPL": _daily_bars()}) == {}

    def test_uncoercible_min_trades_returns_empty(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j) for i, j in self.SPANS]
        assert scoring_edge_ratios(_trades_df(rows), {"AAPL": bars}, min_trades="x") == {}

    # -- the measured value ---------------------------------------------------
    def test_long_ratio_matches_independent_mean_mfe_over_mean_mae(self):
        bars = _daily_bars()
        out = self._run([_trade(bars, i, j) for i, j in self.SPANS], bars)
        assert set(out) == {"AAPL"}
        assert math.isclose(out["AAPL"], _ref_ratio(bars, self.SPANS), rel_tol=1e-12)

    def test_short_side_swaps_excursions(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j, side="short") for i, j in self.SPANS]
        out = self._run(rows, bars)
        assert math.isclose(out["AAPL"], _ref_ratio(bars, self.SPANS, side="short"),
                            rel_tol=1e-12)

    def test_prior_trades_shrinks_toward_neutral(self):
        bars = _daily_bars()
        out = self._run([_trade(bars, i, j) for i, j in self.SPANS], bars, prior_trades=10)
        assert math.isclose(out["AAPL"], _ref_ratio(bars, self.SPANS, prior=10),
                            rel_tol=1e-12)

    def test_below_min_trades_symbol_omitted(self):
        bars = _daily_bars()
        out = self._run([_trade(bars, i, j) for i, j in self.SPANS[:2]], bars)
        assert out == {}

    def test_lookback_keeps_most_recent_measurable_trades(self):
        bars = _daily_bars()
        spans = [(0, 2), (3, 5), (6, 9), (11, 14)]
        out = self._run([_trade(bars, i, j) for i, j in spans], bars,
                        min_trades=2, lookback_trades=2)
        assert math.isclose(out["AAPL"], _ref_ratio(bars, spans[-2:]), rel_tol=1e-12)

    def test_lookback_below_min_is_raised_to_min(self):
        bars = _daily_bars()
        spans = [(0, 2), (3, 5), (6, 9)]
        out = self._run([_trade(bars, i, j) for i, j in spans], bars,
                        min_trades=3, lookback_trades=1)
        assert math.isclose(out["AAPL"], _ref_ratio(bars, spans), rel_tol=1e-12)

    def test_symbol_keys_normalized_but_result_keyed_by_bars_key(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j, symbol="  aapl ") for i, j in self.SPANS]
        out = scoring_edge_ratios(_trades_df(rows), {"Aapl": bars, "": bars},
                                  min_trades=3, prior_trades=0)
        assert list(out) == ["Aapl"]

    def test_symbol_without_trades_is_omitted(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j) for i, j in self.SPANS]
        out = scoring_edge_ratios(_trades_df(rows), {"AAPL": bars, "MSFT": bars},
                                  min_trades=3, prior_trades=0)
        assert set(out) == {"AAPL"}

    def test_open_trade_rows_are_ignored(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j) for i, j in self.SPANS]
        rows.append({**_trade(bars, 16, 18), "exit_ts": None})
        out = self._run(rows, bars)
        assert math.isclose(out["AAPL"], _ref_ratio(bars, self.SPANS), rel_tol=1e-12)

    # -- skipped (unmeasurable) trades never count toward the minimum --------
    def test_truncated_hold_is_skipped(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j) for i, j in self.SPANS[:2]]
        rows.append({"symbol": "AAPL", "side": "long", "entry_ts": "2025-12-01",
                     "entry_price": 100.0, "exit_ts": _day(bars, 4)})
        assert self._run(rows, bars) == {}

    def test_one_session_daily_hold_is_skipped(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j) for i, j in self.SPANS[:2]] + [_trade(bars, 20, 20)]
        assert self._run(rows, bars) == {}

    def test_split_scaled_fill_is_skipped(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j) for i, j in self.SPANS[:2]]
        rows.append(_trade(bars, 10, 14, entry_price=float(bars["Close"].iloc[10]) * 4))
        assert self._run(rows, bars) == {}

    def test_non_numeric_entry_price_is_skipped(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j) for i, j in self.SPANS[:2]]
        rows.append(_trade(bars, 10, 14, entry_price="n/a"))
        assert self._run(rows, bars) == {}

    def test_entry_on_session_without_bar_is_skipped(self):
        bars = _daily_bars()
        # 2026-03-07 is a Saturday: no entry-session bar to scale-check against.
        rows = [_trade(bars, i, j) for i, j in self.SPANS[:2]]
        rows.append({"symbol": "AAPL", "side": "long", "entry_ts": "2026-03-07",
                     "entry_price": 105.0, "exit_ts": _day(bars, 14)})
        assert self._run(rows, bars) == {}

    def test_missing_entry_ts_is_skipped(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j) for i, j in self.SPANS[:2]]
        rows.append({**_trade(bars, 10, 14), "entry_ts": None})
        assert self._run(rows, bars) == {}

    def test_unknown_side_is_skipped(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j) for i, j in self.SPANS[:2]]
        rows.append(_trade(bars, 10, 14, side="sideways"))
        assert self._run(rows, bars) == {}

    def test_flat_trades_give_nan_not_zero_so_symbol_omitted(self):
        # Mean MAE 0 -> the ratio is undefined -> omitted, never 0.0 or inf.
        idx = pd.bdate_range("2026-03-02", periods=20)
        flat = pd.DataFrame({"High": 100.0, "Low": 100.0, "Close": 100.0}, index=idx)
        rows = [_trade(flat, i, j) for i, j in self.SPANS]
        assert self._run(rows, flat) == {}

    @pytest.mark.parametrize("tol, kept", [(0.02, True), ("bad", False),
                                           (-1.0, False), (float("nan"), False)])
    def test_scale_tolerance_bad_values_fail_closed_to_strictest(self, tol, kept):
        bars = _daily_bars()
        rows = [_trade(bars, i, j) for i, j in self.SPANS[:2]]
        # Fill 1% above the entry session's High: inside a 2% tolerance only.
        rows.append(_trade(bars, 10, 14, entry_price=float(bars["High"].iloc[10]) * 1.01))
        out = self._run(rows, bars, scale_tolerance=tol)
        assert ("AAPL" in out) is kept

    # -- bars shapes ----------------------------------------------------------
    def test_bars_without_high_low_omitted(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j) for i, j in self.SPANS]
        assert self._run(rows, bars[["Close"]]) == {}

    def test_string_index_and_unsorted_bars_are_normalized(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j) for i, j in self.SPANS]
        shuffled = bars.iloc[::-1].copy()
        shuffled.index = shuffled.index.strftime("%Y-%m-%d")
        out = self._run(rows, shuffled)
        assert math.isclose(out["AAPL"], _ref_ratio(bars, self.SPANS), rel_tol=1e-12)

    def test_one_bad_symbol_drops_only_that_symbol(self):
        bars = _daily_bars()
        rows = [_trade(bars, i, j) for i, j in self.SPANS]
        rows += [_trade(bars, i, j, symbol="BAD") for i, j in self.SPANS]
        broken = bars.copy()
        broken.index = ["not-a-date"] * len(broken)
        out = scoring_edge_ratios(_trades_df(rows), {"AAPL": bars, "BAD": broken},
                                  min_trades=3, prior_trades=0)
        assert set(out) == {"AAPL"}

    def test_intraday_same_day_hold_is_measured(self):
        idx = pd.date_range("2026-03-02 14:00", periods=7, freq="1h")
        close = np.array([100.0, 101.0, 99.0, 102.0, 103.0, 98.0, 100.0])
        bars = pd.DataFrame({"High": close + 0.5, "Low": close - 0.5, "Close": close},
                            index=idx)
        rows = [{"symbol": "AAPL", "side": "long", "entry_ts": "2026-03-02 15:00",
                 "entry_price": 101.0, "exit_ts": "2026-03-02 18:00"}]
        out = scoring_edge_ratios(_trades_df(rows), {"AAPL": bars},
                                  min_trades=1, prior_trades=0)
        hold = bars.loc["2026-03-02 15:00":"2026-03-02 18:00"]
        mfe = (hold["High"].max() - 101.0) / 101.0
        mae = (101.0 - hold["Low"].min()) / 101.0
        assert math.isclose(out["AAPL"], mfe / mae, rel_tol=1e-12)

    def test_intraday_hold_with_no_bars_is_unmeasured(self):
        idx = pd.date_range("2026-03-02 14:00", periods=7, freq="1h")
        bars = pd.DataFrame({"High": 101.0, "Low": 99.0, "Close": 100.0}, index=idx)
        bars = bars.drop(index=bars.index[2:5])  # gap 16:00..18:00
        rows = [{"symbol": "AAPL", "side": "long", "entry_ts": "2026-03-02 16:10",
                 "entry_price": 100.0, "exit_ts": "2026-03-02 18:50"}]
        assert scoring_edge_ratios(_trades_df(rows), {"AAPL": bars},
                                   min_trades=1, prior_trades=0) == {}

    def test_tz_aware_intraday_bars(self):
        idx = pd.date_range("2026-03-02 14:00", periods=7, freq="1h", tz="UTC")
        close = np.linspace(100.0, 106.0, 7)
        bars = pd.DataFrame({"High": close + 1.0, "Low": close - 1.0, "Close": close},
                            index=idx)
        rows = [{"symbol": "AAPL", "side": "long", "entry_ts": "2026-03-02T15:00:00Z",
                 "entry_price": 101.0, "exit_ts": "2026-03-02T19:00:00Z"}]
        out = scoring_edge_ratios(_trades_df(rows), {"AAPL": bars},
                                  min_trades=1, prior_trades=0)
        assert "AAPL" in out and math.isfinite(out["AAPL"])

    # -- lookahead -------------------------------------------------------------
    def test_trade_exiting_after_last_bar_is_invisible(self):
        bars = _daily_bars(n=16)
        rows = [_trade(bars, i, j) for i, j in self.SPANS]
        base = self._run(rows, bars)
        rows.append({"symbol": "AAPL", "side": "long", "entry_ts": _day(bars, 12),
                     "entry_price": float(bars["Close"].iloc[12]), "exit_ts": "2026-06-01"})
        assert self._run(rows, bars) == base

    def test_perturbing_bars_after_last_exit_leaves_result_bit_identical(self):
        bars = _daily_bars(n=30)
        rows = [_trade(bars, i, j) for i, j in self.SPANS]  # last exit = bar 14
        base = self._run(rows, bars)
        mutated = bars.copy()
        rng = np.random.default_rng(7)
        mutated.iloc[15:, :] = rng.uniform(1.0, 1000.0, size=mutated.iloc[15:, :].shape)
        assert self._run(rows, mutated) == base  # exact float equality


class TestCalibrationCurveEdges:
    class _Store:
        def __init__(self, df=None, exc=None):
            self._df, self._exc = df, exc

        def closed_trades_df(self):
            if self._exc is not None:
                raise self._exc
            return self._df

    def test_read_failure_returns_empty_schema(self):
        out = calibration_curve(self._Store(exc=RuntimeError("db down")))
        assert out.empty and "win_rate" in out.columns

    def test_no_conviction_column_returns_empty(self):
        df = pd.DataFrame({"entry_price": [1.0], "exit_price": [2.0], "side": ["long"]})
        assert calibration_curve(self._Store(df)).empty

    def test_all_rows_missing_values_returns_empty(self):
        df = pd.DataFrame({"conviction": [np.nan], "entry_price": [1.0],
                           "exit_price": [2.0], "side": ["long"]})
        assert calibration_curve(self._Store(df)).empty

    def test_side_aware_wins_and_min_bin_size(self):
        df = pd.DataFrame({
            "conviction": [0.85, 0.86, 0.87, 0.88, 0.15],
            "entry_price": [100.0, 100.0, 100.0, 100.0, 100.0],
            "exit_price": [110.0, 90.0, 95.0, 105.0, 120.0],
            "side": ["long", "short", "long", None, "long"],
            "strategy": ["main_pipeline"] * 5,
        })
        out = calibration_curve(self._Store(df), n_bins=10, min_trades_per_bin=4)
        assert len(out) == 10
        hi = out[(out["bin_low"] >= 0.8 - 1e-9) & (out["bin_high"] <= 0.9 + 1e-9)].iloc[0]
        # long win, short win (90 < 100), long loss, None->long win: 3 / 4.
        assert hi["count"] == 4 and math.isclose(hi["win_rate"], 0.75)
        lo = out[(out["bin_low"] >= 0.1 - 1e-9) & (out["bin_high"] <= 0.2 + 1e-9)].iloc[0]
        assert lo["count"] == 1 and math.isnan(lo["win_rate"])  # below min: NaN
        empty_bin = out[out["count"] == 0].iloc[0]
        assert math.isnan(empty_bin["conviction_mean"])


def _equity_frame(values, start="2026-01-01", freq="D"):
    idx = pd.date_range(start, periods=len(values), freq=freq)
    return pd.DataFrame({"fetched_at": idx, "total_equity": values})


class TestEquityCurveMetrics:
    def _assert_all_nan(self, out, n):
        assert out["n_snapshots"] == n
        for k in ("sharpe_ratio", "calmar_ratio", "max_drawdown",
                  "max_drawdown_duration_days", "cagr"):
            assert math.isnan(out[k]), k

    @pytest.mark.parametrize("frame", [
        None,
        pd.DataFrame(),
        pd.DataFrame({"fetched_at": ["2026-01-01"]}),
        pd.DataFrame({"total_equity": [1.0]}),
    ])
    def test_empty_or_malformed_is_all_nan(self, frame):
        self._assert_all_nan(calculate_equity_curve_metrics(frame), 0)

    def test_unparseable_timestamps_all_dropped(self):
        df = pd.DataFrame({"fetched_at": ["nope", "never"], "total_equity": [1.0, 2.0]})
        self._assert_all_nan(calculate_equity_curve_metrics(df), 0)

    def test_too_few_snapshots_reports_count_but_nan_stats(self):
        n = MIN_SNAPSHOTS_FOR_STATS - 1
        out = calculate_equity_curve_metrics(_equity_frame(100.0 + np.arange(n)))
        self._assert_all_nan(out, n)

    def test_flat_curve_ratios_nan_but_drawdown_and_cagr_real_zero(self):
        out = calculate_equity_curve_metrics(_equity_frame([100.0] * 25))
        assert math.isnan(out["sharpe_ratio"]) and math.isnan(out["calmar_ratio"])
        assert out["max_drawdown"] == 0.0
        assert out["max_drawdown_duration_days"] == 0.0
        assert out["cagr"] == 0.0
        assert out["n_snapshots"] == 25

    def test_known_curve_matches_independent_math(self):
        vals = 100.0 + np.arange(25, dtype=float)
        vals[10], vals[11] = 105.0, 108.0      # peak 109 at day 9; under water days 10-11
        out = calculate_equity_curve_metrics(_equity_frame(vals))
        rets = np.diff(vals) / vals[:-1]
        exp_sharpe = rets.mean() / rets.std(ddof=1) * math.sqrt(252)
        exp_dd = (105.0 - 109.0) / 109.0
        exp_cagr = (vals[-1] / vals[0]) ** (365.25 / 24.0) - 1.0
        assert math.isclose(out["sharpe_ratio"], exp_sharpe, rel_tol=1e-9)
        assert math.isclose(out["max_drawdown"], exp_dd, rel_tol=1e-12)
        assert out["max_drawdown_duration_days"] == 1.0
        assert math.isclose(out["cagr"], exp_cagr, rel_tol=1e-9)
        assert math.isclose(out["calmar_ratio"], exp_cagr / abs(exp_dd), rel_tol=1e-9)

    def test_risk_free_rate_lowers_sharpe(self):
        vals = 100.0 * np.cumprod(1 + np.linspace(-0.01, 0.02, 25))
        base = calculate_equity_curve_metrics(_equity_frame(vals))
        rf = calculate_equity_curve_metrics(_equity_frame(vals), risk_free_rate=0.05)
        assert rf["sharpe_ratio"] < base["sharpe_ratio"]

    def test_same_day_snapshots_deduped_to_last(self):
        vals = 100.0 + np.arange(25, dtype=float)
        df = _equity_frame(vals)
        extra = pd.DataFrame({"fetched_at": [pd.Timestamp("2026-01-01 01:00")],
                              "total_equity": [1.0]})  # later same-day value wins
        out = calculate_equity_curve_metrics(pd.concat([extra, df.iloc[::-1]]))
        # 2026-01-01 00:00 (100) sorts before 01:00 (1.0): the LAST one is 1.0.
        assert out["n_snapshots"] == 25
        exp_cagr = (vals[-1] / 1.0) ** (365.25 / (24.0 - 1.0 / 24.0)) - 1.0
        assert math.isclose(out["cagr"], exp_cagr, rel_tol=1e-9)

    def test_non_positive_start_gives_nan_cagr_and_calmar(self):
        vals = np.concatenate([[0.0], 100.0 + np.arange(24, dtype=float)])
        out = calculate_equity_curve_metrics(_equity_frame(vals))
        assert math.isnan(out["cagr"]) and math.isnan(out["calmar_ratio"])

    def test_non_numeric_equity_degrades_with_row_count(self):
        df = _equity_frame(["abc"] * 25)
        self._assert_all_nan(calculate_equity_curve_metrics(df), 25)


class _FakeHistoricalStore:
    def __init__(self, bars, bulk_exc=None, missing_exc=False):
        self._bars, self._bulk_exc, self._missing_exc = bars, bulk_exc, missing_exc
        self.single_calls = []

    def get_bars_bulk(self, symbols, lookback_days):
        if self._bulk_exc is not None:
            raise self._bulk_exc
        return {s: self._bars[s] for s in symbols if s in self._bars}

    def get_bars(self, sym, lookback_days):
        self.single_calls.append(sym)
        if sym not in self._bars:
            if self._missing_exc:
                raise RuntimeError("vendor down")
            return pd.DataFrame()
        return self._bars[sym]


class _FakeTradeStore:
    def __init__(self, histories, exc_for=()):
        self._h, self._exc_for = histories, set(exc_for)

    def get_trade_history(self, sym):
        if sym in self._exc_for:
            raise RuntimeError("store down")
        return self._h.get(sym, pd.DataFrame())


def _write_log(path, entries):
    import json as _json
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(_json.dumps(e) + "\n" for e in entries)
    return path


def _entry(symbol="AAPL", action="passed", signal="BUY", conviction=0.5,
           ts="2026-01-05T15:00:00Z", trade_id=None):
    return {"symbol": symbol, "action_taken": action, "signal_action": signal,
            "conviction": conviction, "notes": "", "timestamp": ts,
            "signal_ts": ts, "trade_id": trade_id}


class TestRecommendationTrackingEdges:
    TODAY = date(2026, 3, 30)

    def _bars(self):
        return _daily_bars(n=60, start="2026-01-02", base=100.0, step=1.0)

    def test_unreadable_log_returns_empty_sentinel(self, tmp_path):
        out = recommendation_tracking_report(tmp_path, horizon_days=10, _today=self.TODAY,
                                             historical_store=_FakeHistoricalStore({}))
        assert out["rows"] == [] and out["n_signals"] == 0 and out["horizon_days"] == 10
        assert math.isnan(out["model_return_30d"]) and math.isnan(out["delta"])

    def test_no_buy_signals(self, tmp_path):
        log = _write_log(tmp_path / "d.jsonl", [_entry(signal="SELL"), _entry(signal="HOLD")])
        out = recommendation_tracking_report(log, _today=self.TODAY,
                                             historical_store=_FakeHistoricalStore({}))
        assert out["n_signals"] == 0 and out["rows"] == []

    def test_full_join_model_actual_and_delta(self, tmp_path):
        bars = self._bars()
        log = _write_log(tmp_path / "d.jsonl", [
            _entry(action="acted", conviction=0.8, trade_id=1, ts="2026-01-05T15:00:00Z"),
            _entry(action="acted", conviction=None, trade_id=2, ts="2026-01-12T15:00:00Z"),
            _entry(action="passed", conviction=0.4, ts="2026-03-25T15:00:00Z"),  # not complete
        ])
        th = pd.DataFrame({
            "trade_id": [1, 2],
            "entry_price": [100.0, 110.0],
            "exit_price": [120.0, None],          # trade 2 still open
            "entry_ts": ["2026-01-05 15:00", "2026-01-12 15:00"],
            "exit_ts": ["2026-01-25 15:00", None],
        })
        out = recommendation_tracking_report(
            log, transactions_store=_FakeTradeStore({"AAPL": th}), horizon_days=30,
            historical_store=_FakeHistoricalStore({"AAPL": bars}), _today=self.TODAY,
        )
        assert out["n_signals"] == 3 and out["n_acted"] == 2
        assert out["n_completed"] == 2 and out["n_with_exit"] == 2
        r0, r1, r2 = out["rows"]
        # Model return: close at/before signal date vs at/before signal + 30d.
        e0 = float(bars.loc[:"2026-01-05", "Close"].iloc[-1])
        x0 = float(bars.loc[:"2026-02-04", "Close"].iloc[-1])
        assert math.isclose(r0["model_return"], (x0 - e0) / e0)
        assert math.isclose(r0["actual_return"], 0.20) and r0["days_held"] == 20
        # Open trade: latest bar close is the surrogate exit; no days_held.
        last = float(bars["Close"].iloc[-1])
        assert math.isclose(r1["actual_return"], (last - 110.0) / 110.0)
        assert r1["days_held"] is None and r1["conviction"] == 1.0
        assert r2["completed"] is False and math.isnan(r2["model_return"])
        e1 = float(bars.loc[:"2026-01-12", "Close"].iloc[-1])
        x1 = float(bars.loc[:"2026-02-11", "Close"].iloc[-1])
        m1 = (x1 - e1) / e1
        exp_model = (0.8 * r0["model_return"] + 1.0 * m1) / 1.8
        assert math.isclose(out["model_return_30d"], exp_model)
        exp_op = np.mean([0.20, (last - 110.0) / 110.0])
        assert math.isclose(out["operator_return_30d"], exp_op)
        assert math.isclose(out["delta"], exp_op - exp_model)

    def test_unknown_trade_store_error_and_no_store_stay_nan(self, tmp_path):
        bars = self._bars()
        log = _write_log(tmp_path / "d.jsonl", [
            _entry(symbol="AAPL", action="acted", trade_id=99),
            _entry(symbol="MSFT", action="acted", trade_id=1),
        ])
        th = pd.DataFrame({"trade_id": [1], "entry_price": [100.0], "exit_price": [110.0],
                           "entry_ts": [None], "exit_ts": [None]})
        out = recommendation_tracking_report(
            log, transactions_store=_FakeTradeStore({"AAPL": th}, exc_for={"MSFT"}),
            historical_store=_FakeHistoricalStore({"AAPL": bars, "MSFT": bars}),
            _today=self.TODAY,
        )
        assert out["n_acted"] == 2 and out["n_with_exit"] == 0
        assert all(math.isnan(r["actual_return"]) for r in out["rows"])
        assert math.isnan(out["operator_return_30d"]) and math.isnan(out["delta"])
        # No transactions store at all: acted, but nothing to join.
        out2 = recommendation_tracking_report(
            log, historical_store=_FakeHistoricalStore({"AAPL": bars}), _today=self.TODAY)
        assert out2["n_acted"] == 2 and out2["n_with_exit"] == 0

    def test_bulk_prewarm_failure_falls_back_per_symbol(self, tmp_path):
        bars = self._bars()
        log = _write_log(tmp_path / "d.jsonl", [_entry(symbol="AAPL"), _entry(symbol="ZZZ")])
        hs = _FakeHistoricalStore({"AAPL": bars}, bulk_exc=RuntimeError("bulk down"),
                                  missing_exc=True)
        out = recommendation_tracking_report(log, historical_store=hs, _today=self.TODAY)
        assert sorted(hs.single_calls) == ["AAPL", "ZZZ"]
        aapl, zzz = out["rows"]
        assert math.isfinite(aapl["model_return"])
        assert math.isnan(zzz["model_entry_price"]) and math.isnan(zzz["model_return"])

    def test_bad_timestamp_row_skipped_but_counted(self, tmp_path):
        log = _write_log(tmp_path / "d.jsonl", [_entry(ts="not-a-time")])
        out = recommendation_tracking_report(
            log, historical_store=_FakeHistoricalStore({"AAPL": self._bars()}),
            _today=self.TODAY)
        assert out["n_signals"] == 1 and out["rows"] == []

    def test_zero_total_conviction_gives_nan_model_return(self, tmp_path):
        log = _write_log(tmp_path / "d.jsonl", [_entry(conviction=0.0)])
        out = recommendation_tracking_report(
            log, historical_store=_FakeHistoricalStore({"AAPL": self._bars()}),
            _today=self.TODAY)
        assert out["n_completed"] == 1
        assert math.isfinite(out["rows"][0]["model_return"])
        assert math.isnan(out["model_return_30d"])

    def test_model_return_ignores_bars_after_horizon(self, tmp_path):
        # Lookahead: bars after signal + horizon must not move the model return.
        bars = self._bars()
        log = _write_log(tmp_path / "d.jsonl", [_entry(ts="2026-01-05T15:00:00Z")])
        kw = {"horizon_days": 10, "_today": self.TODAY}
        base = recommendation_tracking_report(
            log, historical_store=_FakeHistoricalStore({"AAPL": bars}), **kw)
        mutated = bars.copy()
        mutated.loc["2026-01-16":, "Close"] = 1e6
        out = recommendation_tracking_report(
            log, historical_store=_FakeHistoricalStore({"AAPL": mutated}), **kw)
        assert out["rows"][0]["model_return"] == base["rows"][0]["model_return"]


class TestMaybeFetchIntradayHoldPeriod:
    class _Provider:
        def __init__(self, df=None, exc=None):
            self._df, self._exc = df, exc

        def get_intraday_bars(self, symbol, lookback_days, interval):
            if self._exc is not None:
                raise self._exc
            return self._df

    ENTRY = pd.Timestamp("2026-03-02 15:00")
    EXIT = pd.Timestamp("2026-03-02 18:00")

    @pytest.fixture(autouse=True)
    def _clock_on_the_exit_day(self, monkeypatch):
        """FMP PR 4: pin the bar store's clock to the exit day before the
        16:30 ET cutoff, inside the 30-day hourly window, so every call here
        fetches (a hold is stored, and then served, only once it is final;
        tests/test_fmp_pr4_hold_window_bars.py covers that)."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from data import historical_store

        monkeypatch.setattr(
            historical_store, "_now_et",
            lambda: datetime(2026, 3, 2, 15, 0, tzinfo=ZoneInfo("America/New_York")),
        )

    def _call(self, provider, symbol="AAPL"):
        return EvaluationEngine._maybe_fetch_intraday_hold_period(
            symbol, provider, self.ENTRY, self.EXIT)

    def _hourly(self, tz=None):
        """Naive (``tz=None``): America/New_York wall-clock stamps, as both
        providers return them, for the same instants as 14:00.. UTC."""
        idx = pd.date_range("2026-03-02 14:00", periods=7, freq="1h", tz="UTC")
        if tz is None:
            idx = idx.tz_convert("America/New_York").tz_localize(None)
        return pd.DataFrame({"High": 101.0, "Low": 99.0, "Close": 100.0}, index=idx)

    def test_missing_symbol_or_provider(self):
        assert self._call(self._Provider(self._hourly()), symbol=None) is None
        assert self._call(None) is None

    def test_flag_off_returns_none(self, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "EXCURSION_INTRADAY_ENABLED", False)
        assert self._call(self._Provider(self._hourly())) is None

    def test_flag_on_slices_naive_aware_and_string_indexes(self, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "EXCURSION_INTRADAY_ENABLED", True)
        naive = self._call(self._Provider(self._hourly()))
        assert len(naive) == 4 and naive.index[0] == self.ENTRY
        aware = self._call(self._Provider(self._hourly(tz="UTC")))
        assert len(aware) == 4 and aware.index.tz is None
        as_str = self._hourly()
        as_str.index = as_str.index.strftime("%Y-%m-%d %H:%M")
        assert len(self._call(self._Provider(as_str))) == 4

    @pytest.mark.parametrize("provider_df, exc", [
        (None, None), (pd.DataFrame(), None), (None, RuntimeError("down")),
    ])
    def test_flag_on_degrades_to_none(self, monkeypatch, provider_df, exc):
        from settings import settings
        monkeypatch.setattr(settings, "EXCURSION_INTRADAY_ENABLED", True)
        assert self._call(self._Provider(provider_df, exc)) is None

    def test_flag_on_window_without_bars_is_none(self, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "EXCURSION_INTRADAY_ENABLED", True)
        later = self._hourly()
        later.index = later.index + pd.Timedelta(days=3)
        assert self._call(self._Provider(later)) is None


class _InjectedStore:
    """Duck-typed TransactionsStore: only the batch read evaluate_portfolio uses."""

    def __init__(self, histories):
        self._h = histories

    def get_trade_histories_batch(self, symbols):
        return {s: self._h[s].copy() for s in symbols if s in self._h}


class TestEvaluatePortfolioBranches:
    def _hist(self):
        idx = pd.date_range("2026-06-20", periods=5, freq="D")
        return pd.DataFrame({"High": [101.0, 105.0, 110.0, 108.0, 104.0],
                             "Low": [99.0, 98.0, 95.0, 97.0, 101.0],
                             "Close": [100.0, 103.0, 107.0, 105.0, 103.0]}, index=idx)

    def _trade_df(self, exit_ts="2026-06-24"):
        return pd.DataFrame({"entry_ts": ["2026-06-20"], "exit_ts": [exit_ts],
                             "entry_price": [100.0], "side": ["long"],
                             "strategy": ["main_pipeline"]})

    def test_fetch_technical_raw_provider_and_attribution_and_covar(self):
        class _Provider:
            def __init__(self):
                self.calls = []

            def fetch_technical_raw(self, symbols):
                self.calls.append(list(symbols))
                return {"AAPL": hist}

        hist = self._hist()
        prov = _Provider()
        df = pd.DataFrame({
            "Symbol": ["AAPL", "MSFT"], "sector": ["Tech", "Energy"],
            "position_size": [6000.0, 4000.0], "Price": [102.0, 50.0],
            "VaR_95": [-0.04, -0.08], "Beta": [1.5, 0.5],
            "Relative_Strength": [0.10, 0.02],
        })
        bench = pd.DataFrame({"sector": ["Tech", "Energy"], "weight": [0.5, 0.5],
                              "return": [0.05, 0.01]})
        out = EvaluationEngine().evaluate_portfolio(
            df, bench, data_provider=prov,
            transactions_store=_InjectedStore({"AAPL": self._trade_df()}),
            account_equity=100_000.0,
        )
        assert prov.calls == [["AAPL", "MSFT"]]  # one batched pre-fetch
        a, m = out.iloc[0], out.iloc[1]
        assert math.isclose(a["MAE"], 0.05) and math.isclose(a["MFE"], 0.10)
        assert math.isclose(a["Realized Slippage"],
                            EvaluationEngine().calculate_realized_slippage(100.0, 102.0))
        assert math.isnan(m["MAE"]) and math.isnan(m["Edge Ratio"])  # no trade history
        # stop_loss_pct is derived from |VaR_95|.
        assert list(out["stop_loss_pct"]) == [0.04, 0.08]
        exp_heat = EvaluationEngine().calculate_portfolio_heat(
            out, account_equity=100_000.0)
        assert math.isclose(a["Portfolio_Heat"], exp_heat)
        # Brinson-Fachler: Tech allocation = (0.6 - 0.5) * 0.05 (Brinson-Hood-
        # Beebower form used by calculate_brinson_fachler's Series path).
        bf = EvaluationEngine().calculate_brinson_fachler(
            pd.Series({"Tech": 0.6, "Energy": 0.4}), bench.set_index("sector")["weight"],
            pd.Series({"Tech": 0.10, "Energy": 0.02}), bench.set_index("sector")["return"])
        assert math.isclose(a["BF_Allocation"], round(bf.loc["Tech", "BF_Allocation"], 4))
        assert math.isclose(m["BF_Selection"], round(bf.loc["Energy", "BF_Selection"], 4))
        exp_covar = EvaluationEngine().calculate_tail_dependency(-0.04, 1.5)
        assert math.isclose(a["CoVaR Proxy"], exp_covar)

    def test_prefetch_failure_leaves_excursions_nan(self):
        class _Broken:
            def fetch_technical_raw(self, symbols):
                raise RuntimeError("vendor down")

        df = pd.DataFrame({"Symbol": ["AAPL"], "position_size": [5000.0],
                           "stop_loss_pct": [0.05]})
        out = EvaluationEngine().evaluate_portfolio(
            df, data_provider=_Broken(),
            transactions_store=_InjectedStore({"AAPL": self._trade_df()}))
        row = out.iloc[0]
        assert math.isnan(row["MAE"]) and math.isnan(row["MFE"])
        assert math.isnan(row["BF_Allocation"]) and math.isnan(row["CoVaR Proxy"])

    def test_unsupported_provider_type_gives_nan(self):
        df = pd.DataFrame({"Symbol": ["AAPL"], "position_size": [5000.0],
                           "stop_loss_pct": [0.05]})
        out = EvaluationEngine().evaluate_portfolio(
            df, data_provider=object(),
            transactions_store=_InjectedStore({"AAPL": self._trade_df()}))
        assert math.isnan(out.iloc[0]["MAE"])

    def test_open_trade_measured_through_now(self):
        df = pd.DataFrame({"Symbol": ["AAPL"], "position_size": [5000.0],
                           "stop_loss_pct": [0.05]})
        out = EvaluationEngine().evaluate_portfolio(
            df, data_provider={"AAPL": self._hist()},
            transactions_store=_InjectedStore({"AAPL": self._trade_df(exit_ts=None)}))
        assert math.isclose(out.iloc[0]["MFE"], 0.10)

    def test_no_position_or_stop_columns_are_nan_not_invented(self):
        df = pd.DataFrame({"Symbol": ["AAPL"]})
        out = EvaluationEngine().evaluate_portfolio(df, transactions_store=_InjectedStore({}))
        assert math.isnan(out.iloc[0]["position_size"])
        assert math.isnan(out.iloc[0]["stop_loss_pct"])

    def test_heat_breach_also_halts_pre_macro_action(self):
        df = pd.DataFrame({"Symbol": ["AAPL"], "position_size": [50_000.0],
                           "stop_loss_pct": [0.5], "Action Signal": ["BUY"],
                           "Action_Signal_Pre_Macro": ["STRONG BUY"]})
        out = EvaluationEngine().evaluate_portfolio(
            df, transactions_store=_InjectedStore({}), account_equity=100_000.0)
        assert out.iloc[0]["Action Signal"] == "AVOID (HEAT LIMIT)"
        assert out.iloc[0]["Action_Signal_Pre_Macro"] == "AVOID (HEAT LIMIT)"

    def test_broker_fallback_used_only_without_internal_history(self, monkeypatch):
        from types import SimpleNamespace

        import data.broker_fills_store as bfs
        from settings import settings

        class _FakeBroker:
            def __init__(self, readonly=False):
                pass

            def closed_trades(self):
                mk = lambda sym, px: SimpleNamespace(
                    symbol=sym, entry_ts="2026-06-20", exit_ts="2026-06-24",
                    entry_price=px, exit_price=px * 1.03, quantity=10.0)
                return [mk("AAPL", 100.0), mk("AAPL", 999.0)]  # newest first

        monkeypatch.setattr(settings, "EVAL_BROKER_TRADES_ENABLED", True)
        monkeypatch.setattr(bfs, "BrokerFillsStore", _FakeBroker)
        df = pd.DataFrame({"Symbol": ["AAPL"], "position_size": [5000.0],
                           "stop_loss_pct": [0.05]})
        out = _patched_ee().evaluate_portfolio(df, data_provider={"AAPL": self._hist()})
        assert math.isclose(out.iloc[0]["MAE"], 0.05)  # newest broker trade (100.0)
        assert math.isclose(out.iloc[0]["Edge Ratio"], 2.0)

    def test_broker_fallback_failure_degrades_to_nan(self, monkeypatch):
        import data.broker_fills_store as bfs
        from settings import settings

        class _Boom:
            def __init__(self, readonly=False):
                raise RuntimeError("fills db missing")

        monkeypatch.setattr(settings, "EVAL_BROKER_TRADES_ENABLED", True)
        monkeypatch.setattr(bfs, "BrokerFillsStore", _Boom)
        df = pd.DataFrame({"Symbol": ["AAPL"], "position_size": [5000.0],
                           "stop_loss_pct": [0.05]})
        out = _patched_ee().evaluate_portfolio(df, data_provider={"AAPL": self._hist()})
        assert math.isnan(out.iloc[0]["MAE"])
