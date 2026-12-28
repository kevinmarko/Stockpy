"""Displayed-number bugs: report-card Sharpe, forecast-skill window, HTML dashes, IV edge."""
from __future__ import annotations

import math
import statistics
from datetime import datetime, timezone

import pandas as pd
import pytest

from forecasting.forecast_tracker import ForecastTracker, MODEL_ARIMA, MODEL_NAIVE


def _trades(n=10, hold=10, pcts=(0.05, -0.01)):
    return [
        {"realized_pnl": 1.0, "realized_pnl_pct": pcts[i % len(pcts)],
         "holding_period_days": hold, "exit_ts": f"2026-01-{i + 1:02d}"}
        for i in range(n)
    ]


class TestReportCardSharpe:
    def test_annualizes_by_hold_days(self):
        from pilots.strategy_report_card import _actual_side

        trades = _trades()
        pcts = [t["realized_pnl_pct"] for t in trades]
        expected = statistics.fmean(pcts) / statistics.stdev(pcts) * math.sqrt(365.25 / 10)
        assert _actual_side(trades)["realized_sharpe_proxy"] == pytest.approx(expected)

    def test_unknown_hold_days_is_none(self):
        from pilots.strategy_report_card import _actual_side

        assert _actual_side(_trades(hold=None))["realized_sharpe_proxy"] is None

    def _in_two_parts(self, n=10, unknown_part_of=None):
        """n positions, each closed in two halves; the first half is tagged partial."""
        rows = []
        for i in range(n):
            pct = (0.05, -0.01)[i % 2]
            for part in (0, 1):
                exit_price = 100.0 * (1 + pct)
                rows.append({
                    "trade_id": 2 * i + part, "strategy_id": "main_pipeline", "symbol": f"S{i}", "side": "long",
                    "entry_ts": f"2026-01-{i + 1:02d}T15:00:00", "exit_ts": f"2026-02-{i + 1:02d}T1{5 + part}:00:00",
                    "qty": 5.0, "entry_price": 100.0, "exit_price": exit_price, "commission": 0.0,
                    "realized_pnl": None if unknown_part_of == i and part == 0 else 5.0 * (exit_price - 100.0),
                    "realized_pnl_pct": pct, "holding_period_days": 10,
                    "key_indicators_json": None, "exit_context_json": None,
                    **({"partial_close": 1} if part == 0 else {}),
                })
        return rows

    def test_a_position_closed_in_parts_is_one_trade(self):
        from pilots.strategy_report_card import _actual_side

        whole = _actual_side(_trades())["realized_sharpe_proxy"]
        assert _actual_side(self._in_two_parts())["realized_sharpe_proxy"] == pytest.approx(whole)

    def test_too_few_positions_have_no_sharpe_however_many_closes(self):
        from pilots.strategy_report_card import _actual_side

        assert _actual_side(self._in_two_parts(n=6))["realized_sharpe_proxy"] is None

    def test_a_position_with_an_unknown_part_is_left_out(self):
        from pilots.strategy_report_card import _actual_side

        full = _actual_side(self._in_two_parts(n=12, unknown_part_of=11))["realized_sharpe_proxy"]
        without = _actual_side(self._in_two_parts(n=11))["realized_sharpe_proxy"]
        assert full == pytest.approx(without)

    def test_degenerate_std_is_none(self):
        from pilots.strategy_report_card import _actual_side

        assert _actual_side(_trades(pcts=(0.02,)))["realized_sharpe_proxy"] is None


class TestForecastSkillWindow:
    @pytest.mark.parametrize("horizon,age_bdays", [(90, 95), (30, 400)])
    def test_old_outcomes_show_in_the_widened_window(self, tmp_path, monkeypatch, horizon, age_bdays):
        from pilots import forecast_skill
        from settings import settings

        db = str(tmp_path / "f.db")
        writer = ForecastTracker(db_path=db)
        ts = (pd.Timestamp.now(tz="America/New_York").normalize()
              - pd.offsets.BDay(age_bdays) + pd.Timedelta(hours=12)).tz_convert("UTC").to_pydatetime()
        writer.record_forecasts("AAPL", horizon, {MODEL_ARIMA: 101.0, MODEL_NAIVE: 100.0}, ts)
        writer.update_actuals("AAPL", horizon, 105.0, datetime.now(timezone.utc))
        monkeypatch.setattr(settings, "FORECAST_SKILL_WINDOW_DAYS", 60)
        monkeypatch.setattr(settings, "FORECAST_SKILL_MIN_OBS", 30)
        monkeypatch.setattr(
            "forecasting.forecast_tracker.ForecastTracker",
            lambda *, readonly=False: ForecastTracker(db_path=db, readonly=True),
        )

        view = forecast_skill.forecast_skill_view("AAPL", horizon_days=horizon)

        assert view["completed"] == 2
        assert {r["model_name"] for r in view["error_by_model"]} >= {MODEL_ARIMA}
        assert view["matched_skill"]["n_common_days"] == 1


def _render(tmp_path, row):
    from diagnostics_and_visuals import generate_html_report

    out = tmp_path / "r.html"
    generate_html_report([row], "NEUTRAL", str(out), yield_curve=0.1, credit_spread=1.0,
                         sahm_rule=0.1, real_yield=1.0)
    return out.read_text(encoding="utf-8")


def _cell(html, label):
    return html.split(f'<div class="di-label">{label}</div><div class="di-val">')[1].split("</div>")[0]


class TestHtmlReportDashes:
    LABELS = ("Conviction", "Suggested Size", "GARCH Vol", "Max Drawdown")

    def test_missing_values_are_dashes(self, tmp_path):
        html = _render(tmp_path, {"Symbol": "AAA", "Action_Signal": "HOLD",
                                  "GARCH_Vol": float("nan")})
        assert [_cell(html, k) for k in self.LABELS] == ["—"] * 4
        assert "0.0%" not in html.split('<table id="mainTable">')[1].split("</table>")[0]

    def test_measured_zero_still_prints(self, tmp_path):
        html = _render(tmp_path, {"Symbol": "AAA", "Action_Signal": "HOLD", "Conviction": 0.0,
                                  "SuggestedPct": 0.0, "GARCH_Vol": 0.2, "Max_Drawdown": 0.0})
        assert [_cell(html, k) for k in self.LABELS] == ["0%", "0.00%", "20.0%", "0.0%"]


class TestOptionsIvEdge:
    def test_no_option_data_means_unavailable(self):
        from research_engine import AdvancedResearchEngine

        assert math.isnan(AdvancedResearchEngine().calculate_options_volatility_edge(0.10, 1.0, 100.0))

    def test_column_is_kept_and_nan(self):
        from processing_engine import ProcessingEngine

        idx = pd.bdate_range("2025-01-01", periods=60)
        close = pd.Series([100 + (i % 7) for i in range(60)], index=idx, dtype=float)
        df = pd.DataFrame({"Open": close, "High": close + 1, "Low": close - 1,
                           "Close": close, "Volume": 1000.0}, index=idx)
        metrics = ProcessingEngine().calculate_technicals_vectorized({"AAA": df})["AAA"]
        assert math.isnan(metrics["Options IV Edge"])
