"""
tests/test_pilots_forecast_skill.py
====================================
Tests for ``pilots/forecast_skill.py`` — the per-symbol forecast reliability +
skill-weights + per-model error reader powering ``GET
/symbols/{ticker}/forecast``.

All tests are fully offline: no network, no real ``quant_platform.db`` — each
test writes to a fresh temporary SQLite database via
``forecasting.forecast_tracker.ForecastTracker``'s own write API (mirroring
``tests/test_forecast_tracker.py``'s own fixture convention) and monkeypatches
``ForecastTracker`` construction inside ``forecast_skill_view`` to point at it,
since the view hardcodes ``ForecastTracker(readonly=True)`` against the
default ``quant_platform.db`` path with no ``db_path`` parameter of its own.
"""

from __future__ import annotations

import ast
import pathlib
from datetime import datetime, timezone

import pandas as pd
import pytest

from forecasting.forecast_tracker import (
    ForecastTracker, MODEL_ARIMA, MODEL_MONTE_CARLO, MODEL_MONTE_CARLO_MEDIAN,
)
from pilots import forecast_skill


def _bdays_ago(n):
    """A UTC timestamp at noon US/Eastern, ``n`` business days before today's ET date.

    The tracker dates a forecast by its US/Eastern day. ``now(UTC) - BDay(n)``
    lands on the wrong ET day between 00:00 and ~05:00 UTC (UTC is already on
    the next calendar day), which made a row "due yesterday" come due today and
    failed these tests whenever the suite ran in that window.
    """
    et_today = pd.Timestamp.now(tz="America/New_York").normalize()
    return (et_today - pd.offsets.BDay(n) + pd.Timedelta(hours=12)).tz_convert("UTC").to_pydatetime()


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _point_at(monkeypatch, db_path: str) -> None:
    """Make forecast_skill_view's internal ForecastTracker(readonly=True)
    construction resolve to a tracker over our temp DB instead of the real
    quant_platform.db, without changing the module's public signature."""
    def _fake_tracker(*, readonly: bool = False):
        assert readonly is True  # the view always constructs read-only
        return ForecastTracker(db_path=db_path, readonly=True)

    monkeypatch.setattr(
        "forecasting.forecast_tracker.ForecastTracker", _fake_tracker
    )


def _seed_completed(db_path: str, symbol: str, horizon: int, model: str,
                     forecast_price: float, actual_price: float) -> None:
    writer = ForecastTracker(db_path=db_path)
    # ForecastTracker.update_actuals's eligibility cutoff is
    # `as_of - BDay(horizon_days)` (trading days, not calendar days) — see
    # forecasting/forecast_tracker.py::update_actuals — so the seeded
    # forecast must be at least `horizon` TRADING days old, not just
    # `horizon` calendar days old, for update_actuals to match it below.
    ts = _bdays_ago(horizon + 5)
    writer.record_forecasts(symbol, horizon, {model: forecast_price}, ts)
    writer.update_actuals(symbol, horizon, actual_price, datetime.now(timezone.utc))


# ---------------------------------------------------------------------------
# error_by_model wiring
# ---------------------------------------------------------------------------


class TestErrorByModel:
    def test_empty_view_includes_empty_error_by_model(self):
        """A blank symbol short-circuits to _empty_view before any DB touch --
        error_by_model must still be present and empty (never a missing key,
        which would break a frontend that reads it unconditionally)."""
        result = forecast_skill.forecast_skill_view("", horizon_days=30)
        assert result["error_by_model"] == []

    def test_no_history_returns_empty_error_by_model_with_reason(self, tmp_path, monkeypatch):
        db = str(tmp_path / "empty.db")
        ForecastTracker(db_path=db)  # write-mode: creates schema, no rows
        _point_at(monkeypatch, db)

        result = forecast_skill.forecast_skill_view("AAPL", horizon_days=30)
        assert result["error_by_model"] == []
        assert result["reason"] is not None

    def test_populated_history_shapes_error_by_model(self, tmp_path, monkeypatch):
        db = str(tmp_path / "t.db")
        _seed_completed(db, "AAPL", 30, MODEL_ARIMA, forecast_price=100.0, actual_price=110.0)
        _point_at(monkeypatch, db)

        result = forecast_skill.forecast_skill_view("AAPL", horizon_days=30)
        assert result["reason"] is None
        assert len(result["error_by_model"]) == 1
        row = result["error_by_model"][0]
        assert row["model_name"] == MODEL_ARIMA
        assert row["n"] == 1
        assert row["rmse"] == pytest.approx(10.0, abs=1e-6)
        assert row["mae"] == pytest.approx(10.0, abs=1e-6)
        # Every value is JSON-safe (no NaN/Infinity — CONSTRAINT #4).
        assert isinstance(row["rmse"], float)
        assert isinstance(row["mae"], float)

    def test_multiple_models_sorted_best_first(self, tmp_path, monkeypatch):
        db = str(tmp_path / "t.db")
        _seed_completed(db, "AAPL", 30, MODEL_ARIMA, forecast_price=100.0, actual_price=101.0)
        _seed_completed(db, "AAPL", 30, MODEL_MONTE_CARLO, forecast_price=100.0, actual_price=120.0)
        _point_at(monkeypatch, db)

        result = forecast_skill.forecast_skill_view("AAPL", horizon_days=30)
        names = [r["model_name"] for r in result["error_by_model"]]
        assert names == [MODEL_ARIMA, MODEL_MONTE_CARLO]

    def test_symbol_scoping_does_not_leak_across_tickers(self, tmp_path, monkeypatch):
        db = str(tmp_path / "t.db")
        _seed_completed(db, "AAPL", 30, MODEL_ARIMA, forecast_price=100.0, actual_price=110.0)
        _seed_completed(db, "MSFT", 30, MODEL_ARIMA, forecast_price=200.0, actual_price=250.0)
        _point_at(monkeypatch, db)

        result = forecast_skill.forecast_skill_view("AAPL", horizon_days=30)
        assert len(result["error_by_model"]) == 1
        # MSFT's much larger error (50 vs 10) would be obvious if it leaked in.
        assert result["error_by_model"][0]["mae"] == pytest.approx(10.0, abs=1e-6)

    def test_tracker_construction_failure_degrades_to_empty(self, monkeypatch):
        """If ForecastTracker itself can't even construct (e.g. import error),
        the whole view must degrade to _empty_view rather than raising
        (CONSTRAINT #6) -- exercises the view's outer try/except, not just
        the tracker's own internal dead-lettering."""
        def _boom(*, readonly: bool = False):
            raise RuntimeError("simulated construction failure")

        monkeypatch.setattr(
            "forecasting.forecast_tracker.ForecastTracker", _boom
        )
        result = forecast_skill.forecast_skill_view("AAPL", horizon_days=30)
        assert result["error_by_model"] == []
        assert result["reason"] is not None

    def test_error_by_model_failure_alone_does_not_blank_other_fields(self, tmp_path, monkeypatch):
        """A failure isolated to get_error_by_model must not take down
        reliability_curve/skill_weights/pending/completed -- each field
        degrades independently (mirrors the view's per-field try/except)."""
        db = str(tmp_path / "t.db")
        _seed_completed(db, "AAPL", 30, MODEL_ARIMA, forecast_price=100.0, actual_price=110.0)
        _point_at(monkeypatch, db)

        def _boom(self, symbol, horizon_days, window_days=60):
            raise RuntimeError("simulated failure")

        monkeypatch.setattr(ForecastTracker, "get_error_by_model", _boom)

        result = forecast_skill.forecast_skill_view("AAPL", horizon_days=30)
        assert result["error_by_model"] == []
        # completed_count still works -- proves the outage was scoped.
        assert result["completed"] == 1
        assert result["reason"] is None


# ---------------------------------------------------------------------------
# Import scope guard
# ---------------------------------------------------------------------------


_HEAVY_ENGINE_DENYLIST = {
    "processing_engine",
    "strategy_engine",
    "forecasting_engine",
    "macro_engine",
    "technical_options_engine",
    "main_orchestrator",
    "desktop",
    "signals",
}


def test_never_imports_a_heavy_engine():
    """pilots/forecast_skill.py's own module docstring claims it's a
    'light-module read' safe on the AST-guarded api/pilots_api.py import
    path (forecasting.forecast_tracker, not the forbidden
    forecasting_engine). This pins that claim mechanically, the same pattern
    tests/test_pilots_rolling_beta.py uses for its own module."""
    path = pathlib.Path(forecast_skill.__file__).resolve()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    assert not (roots & _HEAVY_ENGINE_DENYLIST), (
        f"pilots/forecast_skill.py imports a forbidden heavy engine: {roots & _HEAVY_ENGINE_DENYLIST}"
    )


# ---------------------------------------------------------------------------
# Skill-weight window = the live blend's window (forecasting rebuild F1)
# ---------------------------------------------------------------------------


class TestSkillWeightsUseLiveBlendWindow:
    """The screen must show the weights the live blend actually applies:
    ForecastingEngine.generate_forecast calls get_skill_weights with
    settings.FORECAST_SKILL_WINDOW_DAYS / FORECAST_SKILL_MIN_OBS, not the
    method's own 60-day default."""

    @staticmethod
    def _seed_old_completed(db_path: str, days_ago: int, n: int) -> None:
        import sqlite3
        from contextlib import closing
        from datetime import timedelta

        ForecastTracker(db_path=db_path)
        now = datetime.now(timezone.utc)
        with closing(sqlite3.connect(db_path)) as conn, conn:
            for i in range(n):
                ts = (now - timedelta(days=days_ago + i)).isoformat()
                conn.execute(
                    "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
                    "forecast_price, actual_price, squared_error, recorded_at) "
                    "VALUES ('AAPL', ?, 30, ?, 100.0, 101.0, 1.0, ?)",
                    (MODEL_ARIMA, ts, ts),
                )

    def test_rows_older_than_60_days_count_under_a_365_day_window(self, tmp_path, monkeypatch):
        from settings import settings as _settings

        db = str(tmp_path / "t.db")
        self._seed_old_completed(db, days_ago=100, n=3)
        _point_at(monkeypatch, db)
        # min_obs=1: the lookback needed for one 30-day outcome (~87 days) is
        # shorter than both windows, so the window setting alone decides
        # (get_skill_weights only ever widens it -- effective_lookback_days).
        monkeypatch.setattr(_settings, "FORECAST_SKILL_MIN_OBS", 1)

        monkeypatch.setattr(_settings, "FORECAST_SKILL_WINDOW_DAYS", 365)
        assert forecast_skill.forecast_skill_view("AAPL", 30)["skill_weights"] == {MODEL_ARIMA: 1.0}

        monkeypatch.setattr(_settings, "FORECAST_SKILL_WINDOW_DAYS", 60)
        assert forecast_skill.forecast_skill_view("AAPL", 30)["skill_weights"] == {}

    def test_passes_both_live_settings(self, monkeypatch):
        from settings import settings as _settings

        monkeypatch.setattr(_settings, "FORECAST_SKILL_WINDOW_DAYS", 222)
        monkeypatch.setattr(_settings, "FORECAST_SKILL_MIN_OBS", 17)
        seen = {}

        class _FakeTracker:
            def __init__(self, *, readonly=False):
                pass

            def get_forecast_reliability_curve(self, **_kw):
                return None

            def get_skill_weights(self, symbol, horizon_days, window_days=60, min_obs=30):
                seen.update(window_days=window_days, min_obs=min_obs)
                return {}

            def get_error_by_model(self, *_a, **_kw):
                return []

            def pending_count(self, *_a):
                return 0

            def completed_count(self, *_a, **_kw):
                return 0

        monkeypatch.setattr("forecasting.forecast_tracker.ForecastTracker", _FakeTracker)
        forecast_skill.forecast_skill_view("AAPL", 30)
        assert seen == {"window_days": 222, "min_obs": 17}


# ---------------------------------------------------------------------------
# 2026-11 forecast-ledger honesty: matched-subset skill, sub-$1 origin rows
# ---------------------------------------------------------------------------

import math  # noqa: E402


def _seed_day(db: str, symbol: str, days_back: int, prices: dict, actual: float) -> None:
    """One cycle's rows (all models share forecast_ts) matured at ``actual``."""
    writer = ForecastTracker(db_path=db)
    ts = _bdays_ago(days_back)
    writer.record_forecasts(symbol, 30, dict(prices), ts)
    writer.update_actuals(symbol, 30, actual, datetime.now(timezone.utc))


class TestMatchedSkill:
    def test_empty_view_has_an_empty_matched_block(self):
        result = forecast_skill.forecast_skill_view("", horizon_days=30)
        assert result["matched_skill"]["models"] == []
        assert result["matched_skill"]["n_common_days"] == 0

    def test_models_compared_on_the_same_days_best_first(self, tmp_path, monkeypatch):
        db = str(tmp_path / "m.db")
        for back in (40, 41, 42):
            _seed_day(db, "AAPL", back, {MODEL_ARIMA: 104.0, MODEL_MONTE_CARLO: 101.0,
                                         "naive": 110.0}, actual=100.0)
        # an ARIMA-only day: present in ARIMA's own stats, not in the match
        _seed_day(db, "AAPL", 43, {MODEL_ARIMA: 150.0, "naive": 110.0}, actual=100.0)
        _point_at(monkeypatch, db)

        m = forecast_skill.forecast_skill_view("AAPL", horizon_days=30)["matched_skill"]
        assert m["n_common_days"] == 3
        assert [r["model_name"] for r in m["models"]] == [MODEL_MONTE_CARLO, MODEL_ARIMA]
        assert all(r["n"] == 3 for r in m["models"])
        assert m["models"][0]["median_abs_log_error"] == pytest.approx(abs(math.log(1.01)))

    def test_sub_dollar_origin_rows_excluded_from_every_number(self, tmp_path, monkeypatch):
        db = str(tmp_path / "s.db")
        _seed_day(db, "PENY", 40, {MODEL_ARIMA: 0.6, "naive": 0.5}, actual=0.2)
        _point_at(monkeypatch, db)
        result = forecast_skill.forecast_skill_view("PENY", horizon_days=30)
        assert result["error_by_model"] == []
        # The LIVE blend weights are deliberately unchanged by the rule
        # (cold start here: equal weights over the matured models).
        assert result["skill_weights"] == {MODEL_ARIMA: 0.5, "naive": 0.5}
        assert result["pending"] == 0 and result["completed"] == 0
        assert result["matched_skill"]["models"] == []
        assert result["reliability_curve"] == []

    def test_matched_failure_alone_degrades_honestly(self, tmp_path, monkeypatch):
        db = str(tmp_path / "f.db")
        _seed_completed(db, "AAPL", 30, MODEL_ARIMA, forecast_price=100.0, actual_price=110.0)
        _point_at(monkeypatch, db)

        def _boom(self, *a, **k):
            raise RuntimeError("matched read failed")

        monkeypatch.setattr(ForecastTracker, "matched_skill_vs_naive", _boom)
        result = forecast_skill.forecast_skill_view("AAPL", horizon_days=30)
        assert result["matched_skill"]["reason"] == "error"
        assert result["error_by_model"]  # the rest of the view is unaffected


# ---------------------------------------------------------------------------
# 2026-11-23: portfolio aggregate is scale-free (per-row squared log error)
# ---------------------------------------------------------------------------


class TestPortfolioSkillIsScaleFree:
    # The second model is the blend-eligible Monte Carlo model, the GBM median
    # since the 2026-12 forecast review (monte_carlo, the mean, is
    # measurement-only and carries no skill weight).
    @staticmethod
    def _build(db: str, price_scale_b: float) -> None:
        # Symbol A: ARIMA clearly better. Symbol B: ARIMA modestly better.
        # Both at the same 30-day horizon, 3 distinct days each.
        for back in (40, 41, 42):
            _seed_day(db, "AAA", back, {MODEL_ARIMA: 101.0, MODEL_MONTE_CARLO_MEDIAN: 104.0}, actual=100.0)
            s = price_scale_b
            _seed_day(db, "BBB", back, {MODEL_ARIMA: (100.0 + 3.0) * s, MODEL_MONTE_CARLO_MEDIAN: (100.0 + 4.0) * s},
                      actual=100.0 * s)

    def _weights(self, tmp_path, name, scale):
        from pilots.observability import _portfolio_forecast_stats
        db = str(tmp_path / name)
        self._build(db, scale)
        return _portfolio_forecast_stats(db, 30, 365, 2)

    def test_doubling_one_symbols_prices_does_not_change_weights(self, tmp_path):
        base = self._weights(tmp_path, "a.db", 1.0)
        dbl = self._weights(tmp_path, "b.db", 2.0)
        big = self._weights(tmp_path, "c.db", 50.0)
        assert set(base["skill_weights"]) == {MODEL_ARIMA, MODEL_MONTE_CARLO_MEDIAN}
        for other in (dbl, big):
            for k, v in base["skill_weights"].items():
                assert other["skill_weights"][k] == pytest.approx(v, rel=1e-9)
            assert other["n_by_model"] == base["n_by_model"]

    def test_weights_match_hand_computed_msle(self, tmp_path):
        import math
        out = self._weights(tmp_path, "h.db", 1.0)
        # Per row: ln(forecast/actual)^2; each symbol has n_eff = 1 (three days
        # inside one 30-day horizon), so the portfolio MSLE is the plain mean.
        msle_a = (math.log(1.01) ** 2 + math.log(1.03) ** 2) / 2
        msle_m = (math.log(1.04) ** 2 + math.log(1.04) ** 2) / 2
        inv = {MODEL_ARIMA: 1 / msle_a, MODEL_MONTE_CARLO_MEDIAN: 1 / msle_m}
        tot = sum(inv.values())
        assert out["skill_weights"][MODEL_ARIMA] == pytest.approx(inv[MODEL_ARIMA] / tot, rel=1e-6)
        assert out["skill_weights"][MODEL_MONTE_CARLO_MEDIAN] == pytest.approx(inv[MODEL_MONTE_CARLO_MEDIAN] / tot, rel=1e-6)

    def test_symbol_covered_by_one_model_is_not_a_free_average(self, tmp_path):
        """A model alone on a symbol is scored on its own error there, not 1.0."""
        from pilots.observability import _portfolio_forecast_stats
        db = str(tmp_path / "solo.db")
        for back in (40, 41, 42):
            _seed_day(db, "AAA", back, {MODEL_ARIMA: 101.0, MODEL_MONTE_CARLO_MEDIAN: 101.0}, actual=100.0)
            # Monte Carlo alone on BBB, and badly wrong there.
            _seed_day(db, "BBB", back, {MODEL_MONTE_CARLO_MEDIAN: 150.0}, actual=100.0)
        out = _portfolio_forecast_stats(db, 30, 365, 1)  # min_obs 1: both models mature
        assert out["skill_weights"][MODEL_ARIMA] > out["skill_weights"][MODEL_MONTE_CARLO_MEDIAN]
