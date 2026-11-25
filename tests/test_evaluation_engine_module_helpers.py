"""Coverage for evaluation_engine.py's module-level helpers.

Covers ``scoring_edge_ratios`` / ``_symbol_scoring_edge_ratio`` /
``_shrink_edge_ratio``, ``calibration_curve``,
``calculate_equity_curve_metrics``, ``_price_at_or_before`` and
``recommendation_tracking_report``. Every input is built in memory (no network,
no live DB): stores are hand-written fakes and the decision log lives in
``tmp_path``. Missing or unmeasurable inputs must come back NaN / None / empty,
never a fabricated 0.0 (CONSTRAINT #4).
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import evaluation_engine as ee
from evaluation_engine import (
    MIN_SNAPSHOTS_FOR_STATS,
    _price_at_or_before,
    _shrink_edge_ratio,
    _symbol_scoring_edge_ratio,
    calculate_equity_curve_metrics,
    calibration_curve,
    recommendation_tracking_report,
    scoring_edge_ratios,
)
from shared.decision_log import DecisionEntry


# ---------------------------------------------------------------------------
# Fixtures / builders
# ---------------------------------------------------------------------------

def _flat_daily_bars(start: str = "2026-01-05", periods: int = 80,
                     high: float = 102.0, low: float = 99.0, close: float = 100.0) -> pd.DataFrame:
    idx = pd.bdate_range(start, periods=periods)
    return pd.DataFrame(
        {"Open": close, "High": high, "Low": low, "Close": close}, index=idx
    )


def _closed_trades(bars: pd.DataFrame, n: int, *, symbol: str = "AAPL",
                   side: str = "long", entry_price: float = 100.0,
                   hold_sessions: int = 2, start_offset: int = 1) -> pd.DataFrame:
    """``n`` non-overlapping closed trades, each held ``hold_sessions`` sessions."""
    rows = []
    for i in range(n):
        e = start_offset + i * (hold_sessions + 1)
        x = e + hold_sessions
        rows.append({
            "symbol": symbol,
            "side": side,
            "entry_ts": bars.index[e] + pd.Timedelta(hours=15),   # 10:00 ET
            "entry_price": entry_price,
            "exit_ts": bars.index[x] + pd.Timedelta(hours=19),    # 14:00 ET
        })
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# _shrink_edge_ratio
# ---------------------------------------------------------------------------

class TestShrinkEdgeRatio:
    def test_no_prior_returns_ratio_unchanged(self):
        assert _shrink_edge_ratio(2.0, 10, 0) == 2.0

    def test_negative_prior_is_treated_as_zero(self):
        assert _shrink_edge_ratio(2.0, 10, -5) == 2.0

    def test_shrinks_toward_one(self):
        # (10 * 2 + 10 * 1) / 20 = 1.5
        assert _shrink_edge_ratio(2.0, 10, 10) == pytest.approx(1.5)

    def test_nan_stays_nan(self):
        assert math.isnan(_shrink_edge_ratio(float("nan"), 10, 10))

    def test_zero_n_returns_ratio(self):
        assert _shrink_edge_ratio(3.0, 0, 10) == 3.0


# ---------------------------------------------------------------------------
# scoring_edge_ratios / _symbol_scoring_edge_ratio
# ---------------------------------------------------------------------------

class TestScoringEdgeRatios:
    def test_known_ratio_without_shrinkage(self):
        bars = _flat_daily_bars()
        trades = _closed_trades(bars, 12)
        out = scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=10,
                                  lookback_trades=20, prior_trades=0)
        # MFE = 2%, MAE = 1% for every trade -> 2.0
        assert out == {"AAPL": pytest.approx(2.0)}

    def test_shrinkage_applied(self):
        bars = _flat_daily_bars()
        trades = _closed_trades(bars, 10)
        out = scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=10,
                                  lookback_trades=20, prior_trades=10)
        assert out["AAPL"] == pytest.approx(1.5)

    def test_short_side_swaps_excursions(self):
        bars = _flat_daily_bars()
        trades = _closed_trades(bars, 10, side="short")
        out = scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=10, prior_trades=0)
        # short: MFE = (100-99)/100 = 1%, MAE = 2% -> 0.5
        assert out["AAPL"] == pytest.approx(0.5)

    def test_below_min_trades_is_omitted(self):
        bars = _flat_daily_bars()
        trades = _closed_trades(bars, 5)
        assert scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=10) == {}

    def test_lookback_caps_trades_used_most_recent_first(self):
        bars = _flat_daily_bars(periods=120)
        # Early trades: MFE 2%, MAE 1%. Late trades: bars widen so MFE 4%.
        bars.loc[bars.index[60]:, "High"] = 104.0
        early = _closed_trades(bars, 10, start_offset=1)
        late = _closed_trades(bars, 10, start_offset=61)
        trades = pd.concat([early, late], ignore_index=True)
        out = scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=10,
                                  lookback_trades=10, prior_trades=0)
        assert out["AAPL"] == pytest.approx(4.0)

    def test_lookback_below_min_is_raised_to_min(self):
        bars = _flat_daily_bars()
        trades = _closed_trades(bars, 10)
        out = scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=10,
                                  lookback_trades=3, prior_trades=0)
        assert out["AAPL"] == pytest.approx(2.0)

    def test_symbol_keys_are_matched_case_insensitively(self):
        bars = _flat_daily_bars()
        trades = _closed_trades(bars, 10, symbol=" aapl ")
        out = scoring_edge_ratios(trades, {"Aapl": bars, "": bars, 7: bars},
                                  min_trades=10, prior_trades=0)
        assert out == {"Aapl": pytest.approx(2.0)}

    def test_trade_exiting_after_last_bar_is_invisible(self):
        bars = _flat_daily_bars(periods=40)
        trades = _closed_trades(bars, 10)
        # Push one exit past the last bar: only 9 measurable remain.
        trades.loc[0, "exit_ts"] = bars.index[-1] + pd.Timedelta(days=10)
        assert scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=10) == {}

    def test_truncated_hold_is_skipped(self):
        bars = _flat_daily_bars()
        trades = _closed_trades(bars, 10)
        trades.loc[0, "entry_ts"] = bars.index[0] - pd.Timedelta(days=30)
        assert scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=10) == {}

    def test_one_session_hold_on_daily_bars_is_skipped(self):
        bars = _flat_daily_bars()
        trades = _closed_trades(bars, 10, hold_sessions=0)
        assert scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=1) == {}

    def test_scale_mismatch_is_skipped(self):
        bars = _flat_daily_bars()
        # Raw fill at 4x the adjusted bars (a 4:1 split since entry).
        trades = _closed_trades(bars, 10, entry_price=400.0)
        assert scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=1) == {}

    def test_non_numeric_entry_price_is_skipped(self):
        bars = _flat_daily_bars()
        trades = _closed_trades(bars, 10)
        trades["entry_price"] = trades["entry_price"].astype(object)
        trades.loc[0, "entry_price"] = "n/a"
        out = scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=9, prior_trades=0)
        assert out["AAPL"] == pytest.approx(2.0)

    def test_missing_entry_ts_is_skipped(self):
        bars = _flat_daily_bars()
        trades = _closed_trades(bars, 10)
        trades["entry_ts"] = trades["entry_ts"].astype(object)
        trades.loc[0, "entry_ts"] = None
        assert scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=10) == {}
        out = scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=9, prior_trades=0)
        assert out["AAPL"] == pytest.approx(2.0)

    def test_unknown_side_is_unmeasured(self):
        bars = _flat_daily_bars()
        trades = _closed_trades(bars, 10, side="sideways")
        assert scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=1) == {}

    def test_zero_mae_gives_no_value_not_infinity(self):
        # Low == entry: MAE 0 -> NaN Edge Ratio, symbol omitted.
        bars = _flat_daily_bars(low=100.0)
        trades = _closed_trades(bars, 10)
        assert scoring_edge_ratios(trades, {"AAPL": bars}, min_trades=1) == {}

    def test_intraday_bars_measure_exact_window_without_scale_check(self):
        idx = pd.date_range("2026-03-02 14:30", periods=400, freq="30min")
        bars = pd.DataFrame({"High": 102.0, "Low": 99.0, "Close": 100.0}, index=idx)
        rows = []
        for i in range(10):
            rows.append({
                "symbol": "MSFT", "side": "long",
                "entry_ts": idx[5 + i * 20], "entry_price": 100.0,
                "exit_ts": idx[15 + i * 20],
            })
        out = scoring_edge_ratios(pd.DataFrame(rows), {"MSFT": bars},
                                  min_trades=10, prior_trades=0)
        assert out["MSFT"] == pytest.approx(2.0)

    def test_aware_intraday_index_supported(self):
        idx = pd.date_range("2026-03-02 14:30", periods=400, freq="30min", tz="UTC")
        bars = pd.DataFrame({"High": 102.0, "Low": 99.0, "Close": 100.0}, index=idx)
        rows = [{"symbol": "MSFT", "side": "long", "entry_ts": idx[5 + i * 20],
                 "entry_price": 100.0, "exit_ts": idx[15 + i * 20]} for i in range(3)]
        out = scoring_edge_ratios(pd.DataFrame(rows), {"MSFT": bars},
                                  min_trades=3, prior_trades=0)
        assert out["MSFT"] == pytest.approx(2.0)

    def test_string_index_and_unsorted_bars_are_normalised(self):
        bars = _flat_daily_bars()
        trades = _closed_trades(bars, 10)
        shuffled = bars.iloc[::-1].copy()
        shuffled.index = shuffled.index.strftime("%Y-%m-%d")
        out = _symbol_scoring_edge_ratio(trades, shuffled, min_trades=10,
                                         lookback_trades=20, prior_trades=0)
        assert out == pytest.approx(2.0)

    @pytest.mark.parametrize("tol", ["bad", float("nan"), -1.0])
    def test_bad_tolerance_fails_closed_to_strictest(self, tol):
        bars = _flat_daily_bars()
        trades = _closed_trades(bars, 10)
        # A fill just above the day's High passes with 2% tolerance but not 0%.
        trades["entry_price"] = 102.5
        assert _symbol_scoring_edge_ratio(trades, bars, min_trades=1, lookback_trades=20,
                                          scale_tolerance=tol) != _symbol_scoring_edge_ratio(
            trades, bars, min_trades=1, lookback_trades=20, scale_tolerance=0.02)
        assert math.isnan(_symbol_scoring_edge_ratio(
            trades, bars, min_trades=1, lookback_trades=20, scale_tolerance=tol))

    @pytest.mark.parametrize("bars", [None, pd.DataFrame(),
                                      pd.DataFrame({"Close": [1.0]},
                                                   index=pd.DatetimeIndex(["2026-01-05"]))])
    def test_unusable_bars_give_nan(self, bars):
        trades = _closed_trades(_flat_daily_bars(), 3)
        assert math.isnan(_symbol_scoring_edge_ratio(trades, bars, min_trades=1,
                                                     lookback_trades=5))

    @pytest.mark.parametrize("closed", [None, pd.DataFrame(), "not a frame",
                                        pd.DataFrame({"symbol": ["AAPL"]})])
    def test_bad_trade_input_returns_empty(self, closed):
        assert scoring_edge_ratios(closed, {"AAPL": _flat_daily_bars()}) == {}

    def test_no_bars_returns_empty(self):
        trades = _closed_trades(_flat_daily_bars(), 10)
        assert scoring_edge_ratios(trades, {}) == {}
        assert scoring_edge_ratios(trades, None) == {}

    def test_one_failing_symbol_does_not_drop_others(self, monkeypatch):
        bars = _flat_daily_bars()
        trades = pd.concat([_closed_trades(bars, 10, symbol="AAPL"),
                            _closed_trades(bars, 10, symbol="BOOM")], ignore_index=True)
        real = ee._symbol_scoring_edge_ratio

        def flaky(group, b, **kw):
            if group["_sym"].iloc[0] == "BOOM":
                raise RuntimeError("bad symbol")
            return real(group, b, **kw)

        monkeypatch.setattr(ee, "_symbol_scoring_edge_ratio", flaky)
        out = scoring_edge_ratios(trades, {"AAPL": bars, "BOOM": bars},
                                  min_trades=10, prior_trades=0)
        assert out == {"AAPL": pytest.approx(2.0)}

    def test_bad_int_argument_returns_empty(self):
        trades = _closed_trades(_flat_daily_bars(), 10)
        assert scoring_edge_ratios(trades, {"AAPL": _flat_daily_bars()},
                                   min_trades="ten") == {}

    def test_lookahead_free_future_bars_do_not_change_result(self):
        bars = _flat_daily_bars(periods=80)
        trades = _closed_trades(bars, 10)
        base = scoring_edge_ratios(trades, {"AAPL": bars.iloc[:40]},
                                   min_trades=10, prior_trades=0)
        perturbed = bars.copy()
        perturbed.loc[perturbed.index[40]:, ["High", "Low"]] = [500.0, 1.0]
        again = scoring_edge_ratios(trades, {"AAPL": perturbed.iloc[:40]},
                                    min_trades=10, prior_trades=0)
        assert base == again


# ---------------------------------------------------------------------------
# calibration_curve
# ---------------------------------------------------------------------------

class _FakeStore:
    def __init__(self, closed=None, history=None, raise_closed=False, raise_history=False):
        self._closed = closed
        self._history = history or {}
        self._raise_closed = raise_closed
        self._raise_history = raise_history

    def closed_trades_df(self):
        if self._raise_closed:
            raise RuntimeError("db locked")
        return self._closed

    def get_trade_history(self, symbol):
        if self._raise_history:
            raise RuntimeError("db locked")
        return self._history.get(symbol, pd.DataFrame())


class TestCalibrationCurve:
    def _df(self):
        rows = []
        # 6 long trades at conviction 0.85: 3 wins, 3 losses.
        for i in range(6):
            rows.append({"conviction": 0.85, "side": "long", "entry_price": 100.0,
                         "exit_price": 110.0 if i < 3 else 90.0})
        # 5 short trades at conviction 0.15: 4 wins (price fell), side None -> long counts.
        for i in range(5):
            rows.append({"conviction": 0.15, "side": "SHORT ", "entry_price": 100.0,
                         "exit_price": 90.0 if i < 4 else 105.0})
        # 2 trades in the 0.55 bin: under min_trades_per_bin.
        rows.append({"conviction": 0.55, "side": None, "entry_price": 100.0, "exit_price": 101.0})
        rows.append({"conviction": 0.55, "side": "long", "entry_price": 100.0, "exit_price": 99.0})
        # Dropped: missing exit price.
        rows.append({"conviction": 0.95, "side": "long", "entry_price": 100.0, "exit_price": np.nan})
        return pd.DataFrame(rows)

    def test_bins_and_win_rates(self):
        res = calibration_curve(_FakeStore(self._df()), n_bins=10, min_trades_per_bin=5)
        assert list(res.columns) == ee._CALIBRATION_COLUMNS
        assert len(res) == 10
        assert res["count"].dtype.kind == "i"
        hi = res[(res.bin_low < 0.85) & (res.bin_high >= 0.85)].iloc[0]
        assert hi["count"] == 6 and hi["win_rate"] == pytest.approx(0.5)
        assert hi["conviction_mean"] == pytest.approx(0.85)
        lo = res[(res.bin_low < 0.15) & (res.bin_high >= 0.15)].iloc[0]
        assert lo["count"] == 5 and lo["win_rate"] == pytest.approx(0.8)
        mid = res[(res.bin_low < 0.55) & (res.bin_high >= 0.55)].iloc[0]
        assert mid["count"] == 2 and math.isnan(mid["win_rate"])
        empty_bin = res[(res.bin_low < 0.35) & (res.bin_high >= 0.35)].iloc[0]
        assert empty_bin["count"] == 0
        assert math.isnan(empty_bin["conviction_mean"]) and math.isnan(empty_bin["win_rate"])
        # The 0.95 trade had no exit: dropped, never counted as a loss.
        top = res[res.bin_high == 1.0].iloc[0]
        assert top["count"] == 0
        assert (res["perfect_calibration"] == res["bin_center"]).all()

    def test_read_failure_gives_empty_schema(self):
        res = calibration_curve(_FakeStore(raise_closed=True))
        assert res.empty and list(res.columns) == ee._CALIBRATION_COLUMNS

    def test_no_conviction_column_gives_empty(self):
        df = pd.DataFrame({"entry_price": [1.0], "exit_price": [2.0], "side": ["long"]})
        assert calibration_curve(_FakeStore(df)).empty

    def test_empty_frame_gives_empty(self):
        assert calibration_curve(_FakeStore(pd.DataFrame())).empty

    def test_all_rows_missing_conviction_gives_empty(self):
        df = pd.DataFrame({"conviction": [np.nan], "entry_price": [1.0],
                           "exit_price": [2.0], "side": ["long"]})
        assert calibration_curve(_FakeStore(df)).empty


# ---------------------------------------------------------------------------
# calculate_equity_curve_metrics
# ---------------------------------------------------------------------------

def _equity_df(values, start="2026-01-01", freq="D"):
    idx = pd.date_range(start, periods=len(values), freq=freq)
    return pd.DataFrame({"fetched_at": idx.astype(str), "total_equity": values})


class TestEquityCurveMetrics:
    def test_known_drawdown_cagr_and_duration(self):
        vals = [100.0] * 5 + [90.0] * 5 + [100.0] + [110.0] * 14
        res = calculate_equity_curve_metrics(_equity_df(vals))
        assert res["n_snapshots"] == 25
        assert res["max_drawdown"] == pytest.approx(-0.10)
        # Underwater from day 5 to day 9 inclusive: 4 calendar days.
        assert res["max_drawdown_duration_days"] == pytest.approx(4.0)
        expected_cagr = (110.0 / 100.0) ** (365.25 / 24.0) - 1.0
        assert res["cagr"] == pytest.approx(expected_cagr)
        assert res["calmar_ratio"] == pytest.approx(expected_cagr / 0.10)
        assert math.isfinite(res["sharpe_ratio"])

    def test_sharpe_matches_formula_and_risk_free(self):
        rng = np.random.default_rng(7)
        vals = list(100.0 * np.cumprod(1 + rng.normal(0.001, 0.01, 40)))
        df = _equity_df(vals)
        r = pd.Series(vals).pct_change().dropna()
        expected = (r.mean() - 0.05 / 252) / r.std(ddof=1) * math.sqrt(252)
        res = calculate_equity_curve_metrics(df, risk_free_rate=0.05)
        assert res["sharpe_ratio"] == pytest.approx(expected)

    def test_flat_curve_ratios_nan_but_drawdown_and_cagr_zero(self):
        res = calculate_equity_curve_metrics(_equity_df([100.0] * 30))
        assert math.isnan(res["sharpe_ratio"]) and math.isnan(res["calmar_ratio"])
        assert res["max_drawdown"] == 0.0
        assert res["max_drawdown_duration_days"] == 0.0
        assert res["cagr"] == pytest.approx(0.0)

    def test_same_day_snapshots_deduped_to_last(self):
        days = pd.date_range("2026-01-01", periods=MIN_SNAPSHOTS_FOR_STATS, freq="D")
        rows = []
        for i, d in enumerate(days):
            rows.append({"fetched_at": d + pd.Timedelta(hours=9), "total_equity": 1.0})
            rows.append({"fetched_at": d + pd.Timedelta(hours=16), "total_equity": 100.0 + i})
        res = calculate_equity_curve_metrics(pd.DataFrame(rows).sample(frac=1, random_state=1))
        assert res["n_snapshots"] == MIN_SNAPSHOTS_FOR_STATS
        assert res["max_drawdown"] == 0.0  # the 1.0 morning rows were dropped

    def test_too_few_snapshots_all_nan(self):
        res = calculate_equity_curve_metrics(_equity_df([100.0 + i for i in range(5)]))
        assert res["n_snapshots"] == 5
        assert all(math.isnan(res[k]) for k in ee._EQUITY_METRIC_KEYS if k != "n_snapshots")

    @pytest.mark.parametrize("df", [None, pd.DataFrame(),
                                    pd.DataFrame({"fetched_at": ["2026-01-01"]}),
                                    pd.DataFrame({"fetched_at": ["garbage"], "total_equity": [1.0]})])
    def test_empty_or_malformed_gives_nan(self, df):
        res = calculate_equity_curve_metrics(df)
        assert res["n_snapshots"] == 0
        assert math.isnan(res["sharpe_ratio"]) and math.isnan(res["cagr"])

    def test_non_positive_start_gives_nan_cagr(self):
        vals = [0.0] + [100.0 + i for i in range(24)]
        res = calculate_equity_curve_metrics(_equity_df(vals))
        assert math.isnan(res["cagr"]) and math.isnan(res["calmar_ratio"])

    def test_non_numeric_equity_degrades_with_row_count(self):
        df = _equity_df([100.0] * 25)
        df["total_equity"] = ["x"] * 25
        res = calculate_equity_curve_metrics(df)
        assert res["n_snapshots"] == 25
        assert math.isnan(res["sharpe_ratio"])


# ---------------------------------------------------------------------------
# _price_at_or_before
# ---------------------------------------------------------------------------

class TestPriceAtOrBefore:
    def _bars(self):
        idx = pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-08"])
        return pd.DataFrame({"Close": [10.0, 11.0, 12.0]}, index=idx)

    def test_sorted_exact_and_gap(self):
        b = self._bars()
        assert _price_at_or_before(b, datetime(2026, 1, 6, 15)) == 11.0
        assert _price_at_or_before(b, datetime(2026, 1, 7)) == 11.0
        assert math.isnan(_price_at_or_before(b, datetime(2026, 1, 1)))

    def test_unsorted_index_returns_the_latest_date_not_the_last_row(self):
        # Rows Jan 8, Jan 5, Jan 6: the close at/before Jan 9 is Jan 8's 12.0,
        # the latest DATE, not the last ROW (11.0). The last-row answer was the
        # bug fixed in #1372 (this test first pinned it; corrected on merge).
        b = self._bars().iloc[[2, 0, 1]]
        assert _price_at_or_before(b, datetime(2026, 1, 9)) == 12.0
        assert math.isnan(_price_at_or_before(b, datetime(2026, 1, 1)))

    def test_empty_or_none(self):
        assert math.isnan(_price_at_or_before(pd.DataFrame(), datetime(2026, 1, 1)))
        assert math.isnan(_price_at_or_before(None, datetime(2026, 1, 1)))


# ---------------------------------------------------------------------------
# recommendation_tracking_report
# ---------------------------------------------------------------------------

def _write_log(path: Path, entries) -> Path:
    with open(path, "w", encoding="utf-8") as fh:
        for e in entries:
            fh.write(json.dumps(asdict(e)) + "\n")
    return path


def _entry(symbol="AAPL", action_taken="passed", signal_action="BUY", conviction=0.8,
           signal_ts="2026-01-05T15:00:00Z", trade_id=None):
    return DecisionEntry(symbol=symbol, action_taken=action_taken, signal_action=signal_action,
                         conviction=conviction, notes="", timestamp="2026-01-05T16:00:00Z",
                         signal_ts=signal_ts, trade_id=trade_id)


class _FakeHistoricalStore:
    def __init__(self, bars, bulk_raises=False, single_raises=False):
        self._bars = bars
        self.bulk_raises = bulk_raises
        self.single_raises = single_raises
        self.single_calls = []

    def get_bars_bulk(self, symbols, lookback_days=756):
        if self.bulk_raises:
            raise RuntimeError("bulk down")
        return {s: self._bars[s] for s in symbols if s in self._bars and s != "LAZY"}

    def get_bars(self, symbol, lookback_days=756):
        self.single_calls.append(symbol)
        if self.single_raises:
            raise RuntimeError("single down")
        return self._bars.get(symbol, pd.DataFrame())


def _daily_close(start="2026-01-02", periods=60, start_px=100.0, step=1.0):
    idx = pd.date_range(start, periods=periods, freq="D")
    return pd.DataFrame({"Close": start_px + step * np.arange(periods)}, index=idx)


class TestRecommendationTrackingReport:
    TODAY = date(2026, 3, 1)

    def test_missing_log_returns_empty_sentinel(self, tmp_path):
        res = recommendation_tracking_report(tmp_path / "none.jsonl", horizon_days=15,
                                             historical_store=_FakeHistoricalStore({}),
                                             _today=self.TODAY)
        assert res["n_signals"] == 0 and res["rows"] == []
        assert res["horizon_days"] == 15
        assert math.isnan(res["model_return_30d"]) and math.isnan(res["delta"])

    def test_read_failure_returns_sentinel(self, tmp_path, monkeypatch):
        import shared.decision_log as dl

        def boom(_p):
            raise OSError("unreadable")

        monkeypatch.setattr(dl, "read_decisions", boom)
        res = recommendation_tracking_report(tmp_path / "x.jsonl", _today=self.TODAY,
                                             historical_store=_FakeHistoricalStore({}))
        assert res["n_signals"] == 0 and math.isnan(res["operator_return_30d"])

    def test_non_buy_signals_ignored(self, tmp_path):
        log = _write_log(tmp_path / "d.jsonl", [_entry(signal_action="SELL"),
                                                _entry(signal_action="HOLD")])
        res = recommendation_tracking_report(log, historical_store=_FakeHistoricalStore({}),
                                             _today=self.TODAY)
        assert res["n_signals"] == 0 and res["rows"] == []

    def test_model_and_actual_returns_and_delta(self, tmp_path):
        bars = {"AAPL": _daily_close(), "MSFT": _daily_close(start_px=50.0, step=0.0)}
        history = {"AAPL": pd.DataFrame([{
            "trade_id": 7, "entry_price": 103.0, "exit_price": 113.3,
            "entry_ts": "2026-01-05T15:00:00Z", "exit_ts": "2026-01-15T15:00:00Z",
        }])}
        log = _write_log(tmp_path / "d.jsonl", [
            _entry("aapl", action_taken="acted", signal_action="STRONG BUY",
                   conviction=0.75, trade_id=7),
            _entry("MSFT", conviction=0.25),
            # Not completed yet: logged 10 days before "today".
            _entry("MSFT", conviction=0.9, signal_ts="2026-02-19T15:00:00Z"),
        ])
        res = recommendation_tracking_report(
            log, transactions_store=_FakeStore(history=history), horizon_days=30,
            historical_store=_FakeHistoricalStore(bars), _today=self.TODAY,
        )
        assert res["n_signals"] == 3 and res["n_acted"] == 1
        assert res["n_completed"] == 2 and res["n_with_exit"] == 1
        aapl = res["rows"][0]
        # Signal 2026-01-05 -> Close 103; exit 2026-02-04 -> Close 133.
        assert aapl["symbol"] == "AAPL"
        assert aapl["model_entry_price"] == 103.0 and aapl["model_exit_price"] == 133.0
        assert aapl["model_return"] == pytest.approx(30.0 / 103.0)
        assert aapl["actual_return"] == pytest.approx(0.1)
        assert aapl["days_held"] == 10 and aapl["completed"] is True
        pending = res["rows"][2]
        assert pending["completed"] is False
        assert math.isnan(pending["model_return"]) and math.isnan(pending["model_exit_price"])
        expected_model = (0.75 * (30.0 / 103.0) + 0.25 * 0.0) / 1.0
        assert res["model_return_30d"] == pytest.approx(expected_model)
        assert res["operator_return_30d"] == pytest.approx(0.1)
        assert res["delta"] == pytest.approx(0.1 - expected_model)

    def test_open_trade_uses_latest_close_as_surrogate_exit(self, tmp_path):
        bars = {"AAPL": _daily_close()}
        history = {"AAPL": pd.DataFrame([{
            "trade_id": 1, "entry_price": 100.0, "exit_price": np.nan,
            "entry_ts": "2026-01-05", "exit_ts": None,
        }])}
        log = _write_log(tmp_path / "d.jsonl", [_entry(action_taken="acted", trade_id=1)])
        res = recommendation_tracking_report(
            log, transactions_store=_FakeStore(history=history),
            historical_store=_FakeHistoricalStore(bars), _today=self.TODAY,
        )
        row = res["rows"][0]
        assert row["actual_exit_price"] == float(bars["AAPL"]["Close"].iloc[-1])
        assert row["days_held"] is None

    def test_acted_without_store_or_trade_stays_nan(self, tmp_path):
        log = _write_log(tmp_path / "d.jsonl", [
            _entry(action_taken="acted", trade_id=1),
            _entry(action_taken="acted", trade_id=None),
            _entry("MSFT", action_taken="acted", trade_id=99),
        ])
        bars = {"AAPL": _daily_close(), "MSFT": _daily_close()}
        hs = _FakeHistoricalStore(bars)
        # No transactions store at all.
        res = recommendation_tracking_report(log, historical_store=hs, _today=self.TODAY)
        assert res["n_acted"] == 3 and res["n_with_exit"] == 0
        assert all(math.isnan(r["actual_return"]) for r in res["rows"])
        assert math.isnan(res["operator_return_30d"]) and math.isnan(res["delta"])
        # Store present but trade 99 unknown / store raising.
        store = _FakeStore(history={"MSFT": pd.DataFrame([{"trade_id": 5}])})
        res2 = recommendation_tracking_report(log, transactions_store=store,
                                              historical_store=hs, _today=self.TODAY)
        assert res2["n_with_exit"] == 0
        res3 = recommendation_tracking_report(log, transactions_store=_FakeStore(raise_history=True),
                                              historical_store=hs, _today=self.TODAY)
        assert res3["n_with_exit"] == 0

    def test_missing_bars_give_nan_model_prices(self, tmp_path):
        log = _write_log(tmp_path / "d.jsonl", [_entry("ZZZZ")])
        hs = _FakeHistoricalStore({}, single_raises=True)
        res = recommendation_tracking_report(log, historical_store=hs, _today=self.TODAY)
        row = res["rows"][0]
        assert math.isnan(row["model_entry_price"]) and math.isnan(row["model_return"])
        assert res["n_completed"] == 1 and math.isnan(res["model_return_30d"])

    def test_bulk_failure_falls_back_to_per_symbol_fetch(self, tmp_path):
        log = _write_log(tmp_path / "d.jsonl", [_entry(), _entry()])
        hs = _FakeHistoricalStore({"AAPL": _daily_close()}, bulk_raises=True)
        res = recommendation_tracking_report(log, historical_store=hs, _today=self.TODAY)
        assert hs.single_calls == ["AAPL"]  # cached after the first lazy fetch
        assert res["rows"][0]["model_entry_price"] == 103.0

    def test_symbol_missing_from_bulk_is_fetched_lazily(self, tmp_path):
        log = _write_log(tmp_path / "d.jsonl", [_entry("LAZY")])
        hs = _FakeHistoricalStore({"LAZY": _daily_close()})
        res = recommendation_tracking_report(log, historical_store=hs, _today=self.TODAY)
        assert hs.single_calls == ["LAZY"]
        assert res["rows"][0]["model_entry_price"] == 103.0

    def test_none_conviction_defaults_to_full_weight(self, tmp_path):
        log = _write_log(tmp_path / "d.jsonl", [_entry(conviction=None)])
        res = recommendation_tracking_report(
            log, historical_store=_FakeHistoricalStore({"AAPL": _daily_close()}),
            _today=self.TODAY)
        assert res["rows"][0]["conviction"] == 1.0
        assert res["model_return_30d"] == pytest.approx(30.0 / 103.0)

    def test_zero_total_conviction_gives_nan_model_return(self, tmp_path):
        log = _write_log(tmp_path / "d.jsonl", [_entry(conviction=0.0)])
        res = recommendation_tracking_report(
            log, historical_store=_FakeHistoricalStore({"AAPL": _daily_close()}),
            _today=self.TODAY)
        assert math.isnan(res["model_return_30d"])

    def test_bad_timestamp_entry_is_skipped(self, tmp_path):
        log = _write_log(tmp_path / "d.jsonl", [_entry(signal_ts="not-a-date"), _entry()])
        # timestamp fallback is used only when signal_ts is empty; "not-a-date" raises.
        res = recommendation_tracking_report(
            log, historical_store=_FakeHistoricalStore({"AAPL": _daily_close()}),
            _today=self.TODAY)
        assert res["n_signals"] == 2 and len(res["rows"]) == 1

    def test_empty_signal_ts_falls_back_to_operator_timestamp(self, tmp_path):
        log = _write_log(tmp_path / "d.jsonl", [_entry(signal_ts="")])
        res = recommendation_tracking_report(
            log, historical_store=_FakeHistoricalStore({"AAPL": _daily_close()}),
            _today=self.TODAY)
        assert res["rows"][0]["signal_ts"] == "2026-01-05T16:00:00Z"

    def test_historical_store_constructor_failure_degrades(self, tmp_path, monkeypatch):
        import data.historical_store as hsmod

        def boom(*a, **k):
            raise RuntimeError("no db")

        monkeypatch.setattr(hsmod, "HistoricalStore", boom)
        log = _write_log(tmp_path / "d.jsonl", [_entry()])
        res = recommendation_tracking_report(log, _today=self.TODAY)
        assert len(res["rows"]) == 1
        assert math.isnan(res["rows"][0]["model_entry_price"])
