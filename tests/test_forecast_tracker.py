"""
tests/test_forecast_tracker.py
================================
Unit tests for ``forecasting.forecast_tracker.ForecastTracker`` (Tier 2.2).

Covers:
* Table creation on first init (DDL).
* record / update_actuals / get_skill_weights lifecycle.
* Cold-start: fewer than ``min_obs`` observations → equal weights.
* Warm path: inverse-RMSE weighting (better model gets higher weight).
* ``_MIN_MSE`` guard prevents division-by-zero on perfect predictions.
* Missing file / corrupt DB → graceful degradation (returns {}, 0, never raises).
* Full-horizon boundary: forecast is actualized exactly when its full nominal
  horizon has elapsed, never early (see ``test_not_actualized_before_full_horizon_elapses``).
* ``update_actuals`` only touches unactualized rows (idempotency).
* ``pending_count`` and ``completed_count`` return correct values.
* ``ForecastingEngine.__init__`` accepts a ``tracker`` keyword argument.
* ``_blend_with_skill`` static method: skill path and static fallback path.
"""

import math
import numpy as np
import pandas as pd
import os
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Dict
from unittest import mock

import pytest

from forecasting.forecast_tracker import (
    ForecastTracker,
    MODEL_ARIMA,
    MODEL_MONTE_CARLO,
    MODEL_MONTE_CARLO_MEDIAN,
    MODEL_HOLT_WINTERS,
    MODEL_CNN_LSTM,
    MODEL_BLEND,
    MODEL_NAIVE,
    ALL_MODEL_NAMES,
    MC_NOMINAL_COVERAGE,
    MC_INTERVAL_ALPHA,
    _MIN_MSE,
    compute_skill_weights_from_stats,
    compute_coverage_and_interval_score,
    count_non_overlapping_outcomes,
    eastern_trading_day,
    effective_lookback_days,
)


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
# Helpers
# ---------------------------------------------------------------------------

def _make_tracker(tmp_path) -> ForecastTracker:
    db = os.path.join(str(tmp_path), "test_tracker.db")
    return ForecastTracker(db_path=db)


def _record(tracker: ForecastTracker, symbol="AAPL", horizon=30, **model_prices):
    """Helper to record a set of model prices at a given timestamp."""
    ts = _bdays_ago(horizon + 1)  # already past horizon
    tracker.record_forecasts(symbol, horizon, dict(model_prices), ts)
    return ts


def _fill_window(tracker: ForecastTracker, symbol: str, horizon: int, n: int,
                 actual: float, arima_delta: float = 0.0, mc_delta: float = 0.5,
                 spacing: int = 1) -> None:
    """Insert ``n`` completed observations with controlled errors, one every
    ``spacing`` business days (``spacing=horizon`` makes every outcome
    non-overlapping, so ``n`` rows are ``n`` independent observations)."""
    base_price = 100.0
    for i in range(n):
        ts = _bdays_ago(horizon + 2 + i * spacing)
        tracker.record_forecasts(symbol, horizon, {
            MODEL_ARIMA: base_price + arima_delta,
            MODEL_MONTE_CARLO_MEDIAN: base_price + mc_delta,
        }, ts)
        tracker.update_actuals(symbol, horizon, base_price, datetime.now(timezone.utc))


# ---------------------------------------------------------------------------
# Table creation
# ---------------------------------------------------------------------------

class TestTableCreation:
    def test_table_created_on_init(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        import sqlite3
        from contextlib import closing
        db = os.path.join(str(tmp_path), "test_tracker.db")
        with closing(sqlite3.connect(db)) as conn, conn:
            cursor = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='forecast_errors'"
            )
            row = cursor.fetchone()
        assert row is not None, "forecast_errors table was not created"

    def test_table_has_required_columns(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        import sqlite3
        from contextlib import closing
        db = os.path.join(str(tmp_path), "test_tracker.db")
        with closing(sqlite3.connect(db)) as conn, conn:
            cursor = conn.execute("PRAGMA table_info(forecast_errors)")
            cols = {r[1] for r in cursor.fetchall()}
        required = {
            "id", "symbol", "model_name", "horizon_days", "forecast_ts",
            "forecast_price", "actual_price", "squared_error", "recorded_at",
        }
        assert required <= cols

    def test_index_created(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        import sqlite3
        from contextlib import closing
        db = os.path.join(str(tmp_path), "test_tracker.db")
        with closing(sqlite3.connect(db)) as conn, conn:
            cursor = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND name='idx_fe_symbol_model_horizon'"
            )
            row = cursor.fetchone()
        assert row is not None


# ---------------------------------------------------------------------------
# record_forecasts
# ---------------------------------------------------------------------------

class TestRecordForecasts:
    def test_records_positive_prices(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        ts = datetime.now(timezone.utc)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0, MODEL_MONTE_CARLO: 152.0}, ts)
        assert tracker.pending_count("AAPL", 30) == 2

    def test_skips_zero_and_negative_prices(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        ts = datetime.now(timezone.utc)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 0.0, MODEL_MONTE_CARLO: -5.0}, ts)
        assert tracker.pending_count("AAPL", 30) == 0

    def test_symbol_uppercased(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        ts = datetime.now(timezone.utc)
        tracker.record_forecasts("aapl", 30, {MODEL_ARIMA: 150.0}, ts)
        assert tracker.pending_count("AAPL", 30) == 1

    def test_does_not_raise_on_db_error(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        tracker._db_path = "/nonexistent/path/db.sqlite"
        # Should not raise; logs a warning
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, datetime.now(timezone.utc))

    def test_naive_baseline_is_a_registered_model_name(self):
        """MODEL_NAIVE ("naive") is registered alongside the real models so a
        zero-cost persistence baseline can be recorded and later compared
        against -- see forecasting_engine.py's generate_forecast, which
        records it but never adds it to model_forecasts (never blend
        -eligible)."""
        assert MODEL_NAIVE == "naive"
        assert MODEL_NAIVE in ALL_MODEL_NAMES

    def test_naive_baseline_recorded_and_queryable_like_any_other_model(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        ts = datetime.now(timezone.utc)
        tracker.record_forecasts("AAPL", 30, {MODEL_NAIVE: 150.0}, ts)
        assert tracker.pending_count("AAPL", 30) == 1


# ---------------------------------------------------------------------------
# update_actuals
# ---------------------------------------------------------------------------

class TestUpdateActuals:
    def test_actualizes_past_due_forecasts(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        ts = _bdays_ago(31)  # due yesterday (ET), horizon 30
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, ts)
        n = tracker.update_actuals("AAPL", 30, 155.0, datetime.now(timezone.utc))
        assert n == 1

    def test_does_not_actualize_recent_forecasts(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        ts = _bdays_ago(10)  # only 10 days ago, horizon 30
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, ts)
        n = tracker.update_actuals("AAPL", 30, 155.0, datetime.now(timezone.utc))
        assert n == 0

    def test_full_horizon_required_for_actualization(self, tmp_path):
        """A forecast is due on ET-day(forecast_ts) + BDay(h) and is scored
        only once that ET day is strictly in the past (its bar is final) —
        not early (the pre-2026-08 ``tolerance_days`` bug), not on the due
        day itself."""
        tracker = _make_tracker(tmp_path)
        horizon = 10
        # Made Mon 2026-11-02 10:06 ET -> due Mon 2026-11-16 (ET).
        made = datetime(2026, 11, 2, 15, 6, tzinfo=timezone.utc)
        tracker.record_forecasts("AAPL", horizon, {MODEL_ARIMA: 150.0}, made)
        # On the due day itself (even after the close): still pending.
        assert tracker.update_actuals(
            "AAPL", horizon, 155.0, datetime(2026, 11, 16, 23, 0, tzinfo=timezone.utc)
        ) == 0
        # The next ET day: scored.
        assert tracker.update_actuals(
            "AAPL", horizon, 155.0, datetime(2026, 11, 17, 14, 0, tzinfo=timezone.utc)
        ) == 1

    def test_not_actualized_before_full_horizon_elapses(self, tmp_path):
        """Regression test for the early-actualization bug: a forecast must
        NOT be actualized before its full nominal horizon has elapsed, even
        by the old default 5-day 'tolerance' window. A 30-day forecast made
        25 days ago (the exact scenario that used to falsely actualize under
        the removed ``tolerance_days=5`` default) must stay pending."""
        tracker = _make_tracker(tmp_path)
        horizon = 30
        ts_too_early = _bdays_ago(horizon - 5)  # 25 days ago
        tracker.record_forecasts("AAPL", horizon, {MODEL_ARIMA: 150.0}, ts_too_early)
        n = tracker.update_actuals("AAPL", horizon, 155.0, datetime.now(timezone.utc))
        assert n == 0
        assert tracker.pending_count("AAPL", horizon) == 1

    def test_idempotent_already_actualized(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        ts = _bdays_ago(31)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, ts)
        n1 = tracker.update_actuals("AAPL", 30, 155.0, datetime.now(timezone.utc))
        n2 = tracker.update_actuals("AAPL", 30, 155.0, datetime.now(timezone.utc))
        assert n1 == 1
        assert n2 == 0  # already actualized → no rows updated

    def test_squared_error_written_correctly(self, tmp_path):
        import sqlite3
        from contextlib import closing
        tracker = _make_tracker(tmp_path)
        ts = _bdays_ago(31)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, ts)
        tracker.update_actuals("AAPL", 30, 160.0, datetime.now(timezone.utc))
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            row = conn.execute(
                "SELECT squared_error FROM forecast_errors WHERE model_name='arima'"
            ).fetchone()
        assert row is not None
        assert abs(row[0] - 100.0) < 0.01  # (160 - 150)^2 = 100

    def test_does_not_raise_on_db_error(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        tracker._db_path = "/nonexistent/path/db.sqlite"
        result = tracker.update_actuals("AAPL", 30, 155.0, datetime.now(timezone.utc))
        assert result == 0


# ---------------------------------------------------------------------------
# update_actuals -- F5 due-date-close lookup (settings.
# FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED, disabled by conftest.py's own
# autouse fixture by default -- these tests explicitly re-enable it).
# ---------------------------------------------------------------------------

class TestUpdateActualsDueDateLookup:
    def test_disabled_by_default_in_this_suite(self):
        """conftest.py's autouse fixture must have already flipped this off --
        every other TestUpdateActuals test above relies on that to keep
        scoring against the passed-in price."""
        from settings import settings as _settings
        assert _settings.FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED is False

    def test_actualizes_against_due_date_close_not_todays_price(self, tmp_path, monkeypatch):
        """F5 fix: a pending row is scored against the close ON ITS OWN due
        date (forecast_ts + horizon trading bars), not whatever price is
        passed as `actual_price` when update_actuals happens to run -- e.g.
        a backlog of several overdue rows previously all got stamped with
        today's price regardless of how overdue each one was."""
        from settings import settings as _settings
        monkeypatch.setattr(_settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", True)

        tracker = _make_tracker(tmp_path)
        horizon = 30
        made_ts = _bdays_ago(horizon + 5)  # well past due
        tracker.record_forecasts("AAPL", horizon, {MODEL_ARIMA: 150.0}, made_ts)

        # Due date = US/Eastern day of forecast_ts + BDay(h).
        due_ts = pd.Timestamp(eastern_trading_day(made_ts)) + pd.offsets.BDay(horizon)
        # The real due-date close, deliberately far from both the forecast
        # (150.0) and the "today" price passed to update_actuals (155.0) --
        # if the fix regresses to the old today's-price behavior, the
        # assertion on 999.0 below fails loudly.
        bars = pd.DataFrame({"Close": [999.0]}, index=[due_ts])
        fake_store = mock.Mock()
        fake_store.get_bars.return_value = bars

        with mock.patch("data.historical_store.HistoricalStore", return_value=fake_store):
            n = tracker.update_actuals("AAPL", horizon, 155.0, datetime.now(timezone.utc))

        assert n == 1
        fake_store.get_bars.assert_called_once()
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            row = conn.execute(
                "SELECT actual_price, squared_error FROM forecast_errors WHERE model_name='arima'"
            ).fetchone()
        assert row is not None
        assert abs(row[0] - 999.0) < 0.01
        assert abs(row[1] - (999.0 - 150.0) ** 2) < 0.01

    def test_unresolvable_due_date_close_leaves_row_pending(self, tmp_path, monkeypatch):
        """A row whose own due-date close can't be resolved (no historical
        store, a lookup failure) stays PENDING and is retried next cycle --
        it is never stamped with the passed-in price, which is a later
        session's (possibly in-progress) price (CONSTRAINT #4)."""
        from settings import settings as _settings
        monkeypatch.setattr(_settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", True)

        tracker = _make_tracker(tmp_path)
        horizon = 30
        ts = _bdays_ago(horizon + 2)
        tracker.record_forecasts("AAPL", horizon, {MODEL_ARIMA: 150.0}, ts)

        with mock.patch("data.historical_store.HistoricalStore", side_effect=RuntimeError("boom")):
            n = tracker.update_actuals("AAPL", horizon, 155.0, datetime.now(timezone.utc))

        assert n == 0
        assert tracker.pending_count("AAPL", horizon) == 1

    def test_uses_prior_bar_only_when_due_date_is_an_exchange_holiday(self, tmp_path, monkeypatch):
        """Due date with no bar because it is an NYSE holiday (Thanksgiving
        2026-11-26) uses the last completed session before it (Wed 11-25) --
        never the bar after it (Fri 11-27), which would be lookahead."""
        from settings import settings as _settings
        monkeypatch.setattr(_settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", True)

        tracker = _make_tracker(tmp_path)
        # Made Wed 2026-11-25 10:00 ET, h=1 -> due Thu 2026-11-26 (holiday).
        tracker.record_forecasts(
            "AAPL", 1, {MODEL_ARIMA: 150.0}, datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
        )
        bars = pd.DataFrame(
            {"Close": [777.0, 888.0]},
            index=[pd.Timestamp("2026-11-25"), pd.Timestamp("2026-11-27")],
        )
        fake_store = mock.Mock()
        fake_store.get_bars.return_value = bars
        with mock.patch("data.historical_store.HistoricalStore", return_value=fake_store):
            n = tracker.update_actuals(
                "AAPL", 1, 155.0, datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)
            )
        assert n == 1
        assert _arima_actual(tracker) == pytest.approx(777.0)

    def test_missing_regular_session_bar_leaves_row_pending(self, tmp_path, monkeypatch):
        """Due date is a regular session but the store has no bar for it: the
        prior bar is NOT a stand-in (a session was skipped) and the later bar
        is never used -- the row stays pending."""
        from settings import settings as _settings
        monkeypatch.setattr(_settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", True)

        tracker = _make_tracker(tmp_path)
        # Made Mon 2026-11-02 10:06 ET, h=10 -> due Mon 2026-11-16.
        tracker.record_forecasts(
            "AAPL", 10, {MODEL_ARIMA: 150.0}, datetime(2026, 11, 2, 15, 6, tzinfo=timezone.utc)
        )
        bars = pd.DataFrame(
            {"Close": [777.0, 888.0]},
            index=[pd.Timestamp("2026-11-13"), pd.Timestamp("2026-11-17")],
        )
        fake_store = mock.Mock()
        fake_store.get_bars.return_value = bars
        with mock.patch("data.historical_store.HistoricalStore", return_value=fake_store):
            n = tracker.update_actuals(
                "AAPL", 10, 155.0, datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)
            )
        assert n == 0
        assert tracker.pending_count("AAPL", 10) == 1


def _arima_actual(tracker: ForecastTracker, horizon=None):
    import sqlite3
    from contextlib import closing
    sql = "SELECT actual_price FROM forecast_errors WHERE model_name='arima'"
    params: tuple = ()
    if horizon is not None:
        sql += " AND horizon_days = ?"
        params = (horizon,)
    with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
        row = conn.execute(sql, params).fetchone()
    return None if row is None else row[0]


def _bars(closes_by_day: Dict[str, float]) -> pd.DataFrame:
    return pd.DataFrame(
        {"Close": list(closes_by_day.values())},
        index=[pd.Timestamp(d) for d in closes_by_day],
    )


class TestUpdateActualsEasternDueDate:
    """Due date = US/Eastern day of forecast_ts + BDay(h) (the naive gate's
    convention); a row is scored only once that ET day is strictly past, and
    only against the bar dated exactly the due date."""

    @pytest.fixture(autouse=True)
    def _lookup_on(self, monkeypatch):
        from settings import settings as _settings
        monkeypatch.setattr(_settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", True)

    def test_morning_forecast_not_scored_intraday_on_due_day(self, tmp_path):
        """Made 15:06 UTC (10:06 ET) Mon 2026-11-02, h=10 -> due Mon 11-16.
        A cycle at 18:00 UTC on 11-16 (mid-session) must not score it against
        the in-progress 11-16 bar; the store is not even read."""
        tracker = _make_tracker(tmp_path)
        tracker.record_forecasts(
            "AAPL", 10, {MODEL_ARIMA: 150.0}, datetime(2026, 11, 2, 15, 6, tzinfo=timezone.utc)
        )
        fake_store = mock.Mock()
        fake_store.get_bars.return_value = _bars({"2026-11-13": 1013.0, "2026-11-16": 1016.0})
        with mock.patch("data.historical_store.HistoricalStore", return_value=fake_store):
            n = tracker.update_actuals(
                "AAPL", 10, 155.0, datetime(2026, 11, 16, 18, 0, tzinfo=timezone.utc)
            )
        assert n == 0
        assert tracker.pending_count("AAPL", 10) == 1
        fake_store.get_bars.assert_not_called()

    def test_scored_with_due_day_bar_once_complete(self, tmp_path):
        """The next ET day the row is scored with the 11-16 close."""
        tracker = _make_tracker(tmp_path)
        tracker.record_forecasts(
            "AAPL", 10, {MODEL_ARIMA: 150.0}, datetime(2026, 11, 2, 15, 6, tzinfo=timezone.utc)
        )
        fake_store = mock.Mock()
        fake_store.get_bars.return_value = _bars(
            {"2026-11-13": 1013.0, "2026-11-16": 1016.0, "2026-11-17": 1017.0}
        )
        with mock.patch("data.historical_store.HistoricalStore", return_value=fake_store):
            n = tracker.update_actuals(
                "AAPL", 10, 155.0, datetime(2026, 11, 17, 15, 0, tzinfo=timezone.utc)
            )
        assert n == 1
        assert _arima_actual(tracker) == pytest.approx(1016.0)

    def test_missed_cycle_never_uses_the_day_after_due(self, tmp_path):
        """A cycle skipped on 11-17: on 11-18 the row still gets the 11-16
        close, never 11-17's (D+h+1) or 11-18's."""
        tracker = _make_tracker(tmp_path)
        tracker.record_forecasts(
            "AAPL", 10, {MODEL_ARIMA: 150.0}, datetime(2026, 11, 2, 15, 6, tzinfo=timezone.utc)
        )
        fake_store = mock.Mock()
        fake_store.get_bars.return_value = _bars(
            {"2026-11-16": 1016.0, "2026-11-17": 1017.0, "2026-11-18": 1018.0}
        )
        with mock.patch("data.historical_store.HistoricalStore", return_value=fake_store):
            n = tracker.update_actuals(
                "AAPL", 10, 155.0, datetime(2026, 11, 18, 20, 0, tzinfo=timezone.utc)
            )
        assert n == 1
        assert _arima_actual(tracker) == pytest.approx(1016.0)

    def test_late_evening_et_forecast_uses_et_day_not_utc_day(self, tmp_path):
        """Made 2026-11-03 04:30 UTC = Mon 11-02 23:30 ET. Its day is 11-02
        (ET), so h=10 is due 11-16 -- not 11-17 as the UTC day would give."""
        tracker = _make_tracker(tmp_path)
        tracker.record_forecasts(
            "AAPL", 10, {MODEL_ARIMA: 150.0}, datetime(2026, 11, 3, 4, 30, tzinfo=timezone.utc)
        )
        fake_store = mock.Mock()
        fake_store.get_bars.return_value = _bars(
            {"2026-11-16": 1016.0, "2026-11-17": 1017.0}
        )
        with mock.patch("data.historical_store.HistoricalStore", return_value=fake_store):
            # 2026-11-17 04:30 UTC is still 11-16 (ET): the due day, not past.
            assert tracker.update_actuals(
                "AAPL", 10, 155.0, datetime(2026, 11, 17, 4, 30, tzinfo=timezone.utc)
            ) == 0
            assert tracker.update_actuals(
                "AAPL", 10, 155.0, datetime(2026, 11, 17, 15, 0, tzinfo=timezone.utc)
            ) == 1
        assert _arima_actual(tracker) == pytest.approx(1016.0)

    def test_multiple_horizons_share_one_bar_fetch(self, tmp_path):
        """update_actuals with several horizons reads the symbol's bars ONCE
        and scores each row on its own horizon's due date."""
        tracker = _make_tracker(tmp_path)
        made = datetime(2026, 10, 1, 15, 0, tzinfo=timezone.utc)  # Thu 10-01 ET
        tracker.record_forecasts("AAPL", 10, {MODEL_ARIMA: 150.0}, made)  # due Thu 10-15
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, made)  # due Thu 11-12
        tracker.record_forecasts("AAPL", 60, {MODEL_ARIMA: 150.0}, made)  # due 12-24: not yet
        fake_store = mock.Mock()
        fake_store.get_bars.return_value = _bars(
            {"2026-10-15": 1015.0, "2026-11-12": 1112.0, "2026-11-18": 1118.0}
        )
        with mock.patch("data.historical_store.HistoricalStore", return_value=fake_store) as hs:
            n = tracker.update_actuals(
                "AAPL", [10, 30, 60], 155.0, datetime(2026, 11, 19, 15, 0, tzinfo=timezone.utc)
            )
        assert n == 2
        assert hs.call_count == 1
        fake_store.get_bars.assert_called_once()
        assert _arima_actual(tracker, 10) == pytest.approx(1015.0)
        assert _arima_actual(tracker, 30) == pytest.approx(1112.0)
        assert tracker.pending_count("AAPL", 60) == 1


# ---------------------------------------------------------------------------
# get_skill_weights
# ---------------------------------------------------------------------------

class TestGetSkillWeights:
    def test_empty_when_no_history(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        weights = tracker.get_skill_weights("AAPL", 30, window_days=60, min_obs=30)
        assert weights == {}

    def test_cold_start_equal_weights_below_min_obs(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        # Insert only 5 completed rows (below min_obs=30)
        _fill_window(tracker, "AAPL", 30, n=5, actual=100.0)
        weights = tracker.get_skill_weights("AAPL", 30, window_days=60, min_obs=30)
        # Both models are present → equal weights
        assert len(weights) == 2
        for w in weights.values():
            assert abs(w - 0.5) < 1e-9

    def test_warm_path_at_exactly_min_obs(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        # Exactly 30 NON-overlapping outcomes per model (one every 30 business
        # days) → warm path activates. They reach back ~900 business days; the
        # 180-day window is widened per horizon to hold them
        # (effective_lookback_days).
        _fill_window(tracker, "AAPL", 30, n=30, actual=100.0, arima_delta=0.0, mc_delta=2.0,
                     spacing=30)
        weights = tracker.get_skill_weights("AAPL", 30, window_days=180, min_obs=30)
        # ARIMA (perfect prediction, RMSE→clamped) should outweigh MC (off by 2, RMSE=2)
        assert MODEL_ARIMA in weights
        assert MODEL_MONTE_CARLO_MEDIAN in weights
        assert weights[MODEL_ARIMA] > weights[MODEL_MONTE_CARLO_MEDIAN]

    def test_warm_path_weights_sum_to_one(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        _fill_window(tracker, "AAPL", 10, n=35, actual=100.0, arima_delta=0.5, mc_delta=2.0,
                     spacing=10)
        weights = tracker.get_skill_weights("AAPL", 10, window_days=180, min_obs=30)
        assert weights[MODEL_ARIMA] > weights[MODEL_MONTE_CARLO_MEDIAN]
        assert abs(sum(weights.values()) - 1.0) < 1e-9

    def test_min_rmse_guard_applied(self, tmp_path):
        """Perfect model (RMSE=0) should not get infinite weight (clamped to _MIN_MSE)."""
        tracker = _make_tracker(tmp_path)
        # arima_delta=0 → perfect prediction (RMSE=0)
        _fill_window(tracker, "AAPL", 10, n=35, actual=100.0, arima_delta=0.0, mc_delta=5.0,
                     spacing=10)
        weights = tracker.get_skill_weights("AAPL", 10, window_days=180, min_obs=30)
        assert weights[MODEL_ARIMA] > weights[MODEL_MONTE_CARLO_MEDIAN]
        # All weights should be valid floats in (0, 1)
        for w in weights.values():
            assert 0.0 < w <= 1.0
        assert abs(sum(weights.values()) - 1.0) < 1e-9

    def test_returns_empty_on_db_error(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        tracker._db_path = "/nonexistent/path/db.sqlite"
        weights = tracker.get_skill_weights("AAPL", 30)
        assert weights == {}

    def test_window_excludes_old_rows(self, tmp_path):
        """Rows older than window_days should not count toward skill."""
        tracker = _make_tracker(tmp_path)
        import sqlite3
        from contextlib import closing
        # Manually insert a completed row with forecast_ts older than 60 days
        old_ts = (_bdays_ago(90)).isoformat()
        now_iso = datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
                "forecast_price, actual_price, squared_error, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("AAPL", MODEL_ARIMA, 30, old_ts, 150.0, 155.0, 25.0, now_iso),
            )
            conn.commit()
        weights = tracker.get_skill_weights("AAPL", 30, window_days=60, min_obs=1)
        assert weights == {}  # row is outside the window

    # -- effective (non-overlapping) observation counting, 2026-11-19 review
    # finding 12 ------------------------------------------------------------

    def test_overlapping_daily_rows_are_not_independent_observations(self, tmp_path):
        """35 consecutive daily rows of a 30-day forecast overlap almost
        entirely (2 independent outcomes), so they must NOT end the cold
        start at min_obs=30 -- even though ARIMA is clearly better on them."""
        tracker = _make_tracker(tmp_path)
        _fill_window(tracker, "AAPL", 30, n=35, actual=100.0, arima_delta=0.0, mc_delta=5.0)
        weights = tracker.get_skill_weights("AAPL", 30, window_days=180, min_obs=30)
        assert weights == {MODEL_ARIMA: pytest.approx(0.5), MODEL_MONTE_CARLO_MEDIAN: pytest.approx(0.5)}
        # The same rows spaced one horizon apart are 35 outcomes: warm.
        tracker2 = ForecastTracker(db_path=os.path.join(str(tmp_path), "spaced.db"))
        _fill_window(tracker2, "AAPL", 30, n=35, actual=100.0, arima_delta=0.0, mc_delta=5.0,
                     spacing=30)
        warm = tracker2.get_skill_weights("AAPL", 30, window_days=180, min_obs=30)
        assert warm[MODEL_ARIMA] > 0.99

    def test_effective_count_threshold_is_exact(self, tmp_path):
        """29 non-overlapping outcomes stay cold at min_obs=30; 30 warm up."""
        t29 = ForecastTracker(db_path=os.path.join(str(tmp_path), "a.db"))
        _fill_window(t29, "AAPL", 10, n=29, actual=100.0, arima_delta=0.0, mc_delta=2.0, spacing=10)
        assert t29.get_skill_weights("AAPL", 10, window_days=60, min_obs=30) == {
            MODEL_ARIMA: pytest.approx(0.5), MODEL_MONTE_CARLO_MEDIAN: pytest.approx(0.5),
        }
        t30 = ForecastTracker(db_path=os.path.join(str(tmp_path), "b.db"))
        _fill_window(t30, "AAPL", 10, n=30, actual=100.0, arima_delta=0.0, mc_delta=2.0, spacing=10)
        w = t30.get_skill_weights("AAPL", 10, window_days=60, min_obs=30)
        assert w[MODEL_ARIMA] > w[MODEL_MONTE_CARLO_MEDIAN]

    def test_graduated_degrade_mature_model_alone_carries_weight(self, tmp_path):
        """ARIMA has 30 non-overlapping outcomes; Holt-Winters has 40 daily
        rows but they overlap (4 outcomes at h=10). ARIMA is mature, HW is
        not: HW is absent from the weights (not 0.0) and does not drag ARIMA
        back to a cold-start split."""
        import sqlite3
        from contextlib import closing
        tracker = _make_tracker(tmp_path)
        now = datetime.now(timezone.utc)
        rows = []
        for i in range(30):
            ts = _bdays_ago(12 + 10 * i).isoformat()
            rows.append(("AAPL", MODEL_ARIMA, 10, ts, 101.0, 100.0, 1.0, ts))
        for i in range(40):
            ts = _bdays_ago(12 + i).isoformat()
            rows.append(("AAPL", MODEL_HOLT_WINTERS, 10, ts, 100.5, 100.0, 0.25, ts))
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            conn.executemany(
                "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
                "forecast_price, actual_price, squared_error, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        weights = tracker.get_skill_weights("AAPL", 10, window_days=365, min_obs=30)
        # HW's lower MSE (0.25 < 1.0) must not buy it weight on overlapping evidence.
        assert weights == {MODEL_ARIMA: pytest.approx(1.0)}
        # Under the old raw row count HW (40 rows) would have been mature and won.
        assert compute_skill_weights_from_stats(
            {MODEL_ARIMA: (30, 1.0), MODEL_HOLT_WINTERS: (40, 0.25)}, 30,
        )[MODEL_HOLT_WINTERS] == pytest.approx(0.8)

    def test_intraday_duplicates_count_once_and_mse_is_per_day(self, tmp_path):
        """Pre-F1 hourly duplicates (several rows on one US/Eastern day, NULL
        forecast_day) collapse to the LAST row of the day, for both the
        effective count and the MSE."""
        import sqlite3
        from contextlib import closing
        tracker = _make_tracker(tmp_path)
        now = datetime.now(timezone.utc)
        rows = []
        for i in range(30):
            day_ts = pd.Timestamp(_bdays_ago(12 + 10 * i)).normalize() + pd.Timedelta(hours=15)
            for k, se in enumerate((100.0, 100.0, 4.0)):  # last row of the day: se=4
                ts = (day_ts + pd.Timedelta(hours=k)).isoformat()
                rows.append(("AAPL", MODEL_ARIMA, 10, ts, 102.0, 100.0, se, ts))
            ts = day_ts.isoformat()
            rows.append(("AAPL", MODEL_MONTE_CARLO_MEDIAN, 10, ts, 103.0, 100.0, 9.0, ts))
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            conn.executemany(
                "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
                "forecast_price, actual_price, squared_error, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        weights = tracker.get_skill_weights("AAPL", 10, window_days=365, min_obs=30)
        # per-day MSE: arima 4, mc 9 -> inverse-MSE weights 9/13 and 4/13
        # (the raw-row average, 68, would have made ARIMA the worse model).
        assert weights[MODEL_ARIMA] == pytest.approx(9.0 / 13.0)
        assert weights[MODEL_MONTE_CARLO_MEDIAN] == pytest.approx(4.0 / 13.0)

    def test_lookback_is_widened_to_hold_min_obs_outcomes(self, tmp_path):
        """30 non-overlapping h=10 outcomes reach ~300 business days back;
        a 60-day window alone could hold ~3. The lookback is widened per
        horizon (effective_lookback_days), never shortened."""
        tracker = _make_tracker(tmp_path)
        _fill_window(tracker, "AAPL", 10, n=30, actual=100.0, arima_delta=0.0, mc_delta=2.0, spacing=10)
        w = tracker.get_skill_weights("AAPL", 10, window_days=60, min_obs=30)
        assert w[MODEL_ARIMA] > 0.99


class TestEffectiveObservationCounting:
    def test_contiguous_days_count_one_per_horizon(self):
        days = pd.bdate_range("2026-01-05", periods=60)
        assert count_non_overlapping_outcomes(days, 10) == 6
        assert count_non_overlapping_outcomes(days, 30) == 2
        assert count_non_overlapping_outcomes(days, 90) == 1
        assert count_non_overlapping_outcomes(days, 1) == 60

    def test_days_spaced_one_horizon_apart_all_count(self):
        days = pd.bdate_range("2026-01-05", periods=12, freq=pd.offsets.BDay(10))
        assert count_non_overlapping_outcomes(days, 10) == 12
        # One business day short of a horizon apart: every other one counts.
        days9 = pd.bdate_range("2026-01-05", periods=12, freq=pd.offsets.BDay(9))
        assert count_non_overlapping_outcomes(days9, 10) == 6

    def test_gaps_in_the_ledger_are_not_penalized(self):
        """Five forecasts a month apart are five independent 10-day outcomes
        (a naive n // h would say 0)."""
        days = ["2026-01-05", "2026-02-05", "2026-03-05", "2026-04-06", "2026-05-05"]
        assert count_non_overlapping_outcomes(days, 10) == 5

    def test_duplicates_unparsable_and_empty(self):
        assert count_non_overlapping_outcomes([], 10) == 0
        assert count_non_overlapping_outcomes(["not a date", None], 10) == 0
        assert count_non_overlapping_outcomes(["2026-01-05"] * 5, 10) == 1
        # Order doesn't matter; tz-aware timestamps are taken by their date.
        assert count_non_overlapping_outcomes(
            [pd.Timestamp("2026-01-20", tz="UTC"), pd.Timestamp("2026-01-05", tz="UTC")], 10,
        ) == 2

    def test_nonpositive_horizon_counts_distinct_days(self):
        assert count_non_overlapping_outcomes(["2026-01-05", "2026-01-06"], 0) == 2

    def test_effective_lookback_days(self):
        # (min_obs + 1) horizons of trading days at 365.25/252 calendar days each.
        assert effective_lookback_days(365, 10, 30) == math.ceil(31 * 10 * 365.25 / 252)
        assert effective_lookback_days(365, 90, 30) == math.ceil(31 * 90 * 365.25 / 252)
        # A window already long enough is kept, never shortened.
        assert effective_lookback_days(5000, 10, 30) == 5000
        assert effective_lookback_days(60, 10, 1) == 60


# ---------------------------------------------------------------------------
# compute_skill_weights_from_stats -- the shared pure function (graduated-
# degrade convention, CLAUDE.md) backing get_skill_weights above AND
# pilots/observability.py's two bulk-SQL siblings.
# ---------------------------------------------------------------------------

class TestComputeSkillWeightsFromStats:
    def test_empty_stats_returns_empty(self):
        assert compute_skill_weights_from_stats({}, min_obs=30) == {}

    def test_full_cold_start_no_model_mature_equal_weights(self):
        """Nobody has cleared min_obs -> equal weights across every model
        present, unchanged from prior behavior."""
        stats = {MODEL_ARIMA: (5, 1.0), MODEL_MONTE_CARLO_MEDIAN: (3, 4.0)}
        weights = compute_skill_weights_from_stats(stats, min_obs=30)
        assert weights == {MODEL_ARIMA: pytest.approx(0.5), MODEL_MONTE_CARLO_MEDIAN: pytest.approx(0.5)}

    def test_graduated_degrade_excludes_immature_model(self):
        """One model mature, one not -> the immature model is ABSENT from
        the result (not weight 0.0), and the mature model gets full weight
        -- the bug fix this function exists to centralize."""
        stats = {MODEL_ARIMA: (30, 1.0), MODEL_MONTE_CARLO: (3, 4.0)}
        weights = compute_skill_weights_from_stats(stats, min_obs=10)
        assert weights == {MODEL_ARIMA: pytest.approx(1.0)}
        assert MODEL_MONTE_CARLO not in weights

    def test_multiple_mature_models_inverse_mse_weighted(self):
        """Two mature models, one immature -> the immature model is
        excluded and the two mature models split inverse-MSE weight
        between themselves (not diluted by the immature model)."""
        stats = {
            MODEL_ARIMA: (30, 1.0),          # MSE = 1.0
            MODEL_HOLT_WINTERS: (40, 4.0),   # MSE = 4.0
            MODEL_MONTE_CARLO: (2, 100.0),   # immature -> excluded
        }
        weights = compute_skill_weights_from_stats(stats, min_obs=10)
        assert MODEL_MONTE_CARLO not in weights
        assert set(weights) == {MODEL_ARIMA, MODEL_HOLT_WINTERS}
        # arima has the lower MSE -> should get the larger weight.
        assert weights[MODEL_ARIMA] > weights[MODEL_HOLT_WINTERS]
        assert weights[MODEL_ARIMA] == pytest.approx(4.0 / 5.0)
        assert sum(weights.values()) == pytest.approx(1.0)

    def test_min_mse_guard_applied_over_mature_subset(self):
        """A perfect (MSE=0) mature model is clamped to _MIN_MSE rather
        than assigned infinite weight."""
        stats = {MODEL_ARIMA: (30, 0.0), MODEL_HOLT_WINTERS: (30, 25.0)}
        weights = compute_skill_weights_from_stats(stats, min_obs=10)
        assert all(0.0 < w <= 1.0 for w in weights.values())
        assert sum(weights.values()) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# get_error_by_model
# ---------------------------------------------------------------------------

class TestGetErrorByModel:
    def test_empty_when_no_history(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        rows = tracker.get_error_by_model("AAPL", 30, window_days=60)
        assert rows == []

    def test_rmse_and_mae_computed_correctly(self, tmp_path):
        """Known, hand-computable errors: 3 rows off by exactly +10, +10, -10
        (actual=110/110/90 vs forecast=100 each time) -> squared_error =
        100/100/100 -> RMSE = 10; abs_error = 10/10/10 -> MAE = 10. RMSE and
        MAE agree here only because every error has the same magnitude —
        proves both are computed from the persisted price columns (no
        migration), not just RMSE."""
        tracker = _make_tracker(tmp_path)
        for actual in (110.0, 110.0, 90.0):
            ts = _bdays_ago(31)
            tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 100.0}, ts)
            tracker.update_actuals("AAPL", 30, actual, datetime.now(timezone.utc))

        rows = tracker.get_error_by_model("AAPL", 30, window_days=180)
        assert len(rows) == 1
        row = rows[0]
        assert row["model_name"] == MODEL_ARIMA
        assert row["n"] == 3
        assert row["rmse"] == pytest.approx(10.0, abs=1e-6)
        assert row["mae"] == pytest.approx(10.0, abs=1e-6)

    def test_mae_diverges_from_rmse_with_mixed_error_magnitudes(self, tmp_path):
        """RMSE penalizes large errors more than MAE — errors of 0, 0, 30
        give MAE=10 (simple average) but RMSE=sqrt(900/3)=~17.3 (quadratic
        average). If MAE were accidentally computed as sqrt(mse) instead of
        its own AVG(ABS(...)), this would fail."""
        tracker = _make_tracker(tmp_path)
        for actual in (100.0, 100.0, 130.0):
            ts = _bdays_ago(31)
            tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 100.0}, ts)
            tracker.update_actuals("AAPL", 30, actual, datetime.now(timezone.utc))

        rows = tracker.get_error_by_model("AAPL", 30, window_days=180)
        assert len(rows) == 1
        row = rows[0]
        assert row["mae"] == pytest.approx(10.0, abs=1e-6)
        assert row["rmse"] == pytest.approx(17.32, abs=0.01)
        assert row["rmse"] != pytest.approx(row["mae"], abs=1e-6)

    def test_sorted_ascending_by_rmse_best_first(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        _fill_window(tracker, "AAPL", 30, n=35, actual=100.0, arima_delta=0.0, mc_delta=5.0)
        rows = tracker.get_error_by_model("AAPL", 30, window_days=180)
        assert [r["model_name"] for r in rows] == [MODEL_ARIMA, MODEL_MONTE_CARLO_MEDIAN]  # _fill_window seeds the blend-eligible MC model (2026-12)
        assert rows[0]["rmse"] <= rows[1]["rmse"]

    def test_pending_only_rows_excluded(self, tmp_path):
        """A forecast recorded but never actualized must not contribute --
        matches get_skill_weights' and get_forecast_reliability_curve's own
        actual_price IS NOT NULL filter."""
        tracker = _make_tracker(tmp_path)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 100.0}, datetime.now(timezone.utc))
        rows = tracker.get_error_by_model("AAPL", 30)
        assert rows == []

    def test_window_excludes_old_rows(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        import sqlite3
        from contextlib import closing
        old_ts = (_bdays_ago(90)).isoformat()
        now_iso = datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
                "forecast_price, actual_price, squared_error, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("AAPL", MODEL_ARIMA, 30, old_ts, 100.0, 110.0, 100.0, now_iso),
            )
            conn.commit()
        rows = tracker.get_error_by_model("AAPL", 30, window_days=60)
        assert rows == []

    def test_does_not_raise_on_db_error(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        tracker._db_path = "/nonexistent/path/db.sqlite"
        rows = tracker.get_error_by_model("AAPL", 30)
        assert rows == []

    def test_no_migration_needed_uses_existing_columns_only(self, tmp_path):
        """Regression guard for the specific claim in the method's docstring:
        forecast_price/actual_price were already persisted columns before
        this method existed, so MAE must be derivable without any DDL change
        BEYOND the forecast_lower/forecast_upper migration every fresh table
        already includes (WP6 -- coverage_report/interval_score_stats).
        Asserts the schema is exactly the documented 11 columns while
        get_error_by_model still returns a real MAE."""
        import sqlite3
        from contextlib import closing
        tracker = _make_tracker(tmp_path)
        ts = _bdays_ago(31)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 100.0}, ts)
        tracker.update_actuals("AAPL", 30, 108.0, datetime.now(timezone.utc))

        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(forecast_errors)").fetchall()}
        assert cols == {
            "id", "symbol", "model_name", "horizon_days", "forecast_ts",
            "forecast_price", "actual_price", "squared_error",
            "forecast_lower", "forecast_upper", "recorded_at",
            # forecasting rebuild F1: the US/Eastern trading-day upsert key.
            "forecast_day",
            # forecasting rebuild F3: naive-gate metadata (gated_blend rows).
            "gate_fallback", "gate_admitted",
            # 2026-11: published-blend composition (blend rows only).
            "blend_models",
            # 2026-11: forecast-ledger honesty (price at origin, unscorable).
            "origin_price", "unscorable_reason",
            # 2026-11-25: Monte Carlo band calibration factor (monte_carlo rows).
            "band_scale",
            # 2026-11-25: the plain due-date share price (price score).
            "actual_price_raw",
            "squared_error_raw",
        }

        rows = tracker.get_error_by_model("AAPL", 30, window_days=180)
        assert rows[0]["mae"] == pytest.approx(8.0, abs=1e-6)


# ---------------------------------------------------------------------------
# pending_count and completed_count
# ---------------------------------------------------------------------------

class TestCountHelpers:
    def test_pending_count_increases_on_record(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        ts = datetime.now(timezone.utc)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0, MODEL_MONTE_CARLO: 151.0}, ts)
        assert tracker.pending_count("AAPL", 30) == 2

    def test_pending_decreases_after_actualize(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        ts = _bdays_ago(31)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, ts)
        tracker.update_actuals("AAPL", 30, 155.0, datetime.now(timezone.utc))
        assert tracker.pending_count("AAPL", 30) == 0

    def test_completed_count_increases_after_actualize(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        # _fill_window records 2 models (arima + mc) per iteration
        # so n=5 iterations → 10 completed rows total
        _fill_window(tracker, "AAPL", 30, n=5, actual=100.0)
        assert tracker.completed_count("AAPL", 30, window_days=180) == 10

    def test_pending_count_returns_zero_on_db_error(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        tracker._db_path = "/nonexistent/path/db.sqlite"
        assert tracker.pending_count("AAPL", 30) == 0

    def test_completed_count_returns_zero_on_db_error(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        tracker._db_path = "/nonexistent/path/db.sqlite"
        assert tracker.completed_count("AAPL", 30) == 0


# ---------------------------------------------------------------------------
# get_covered_symbols
# ---------------------------------------------------------------------------

class TestGetCoveredSymbols:
    """Regression coverage for ``get_covered_symbols`` (added in PR
    #fix-known-open-gaps to feed ``data.portfolio_sync.build_sync_report``'s
    ``forecast_available`` field). The as-shipped version queried a
    nonexistent ``forecasts`` table and referenced a nonexistent
    ``self.readonly`` attribute in its ``finally`` block, so it always raised
    -- silently swallowed by every real caller's blanket ``except Exception``
    -- meaning ``forecast_available`` was unconditionally False regardless of
    real forecast coverage. These tests exercise the real (unmocked) SQLite
    path end-to-end so a regression of either bug fails loudly.
    """

    def test_returns_symbol_with_recent_forecast(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, datetime.now(timezone.utc))
        assert tracker.get_covered_symbols(horizon_days=30) == ["AAPL"]

    def test_excludes_symbol_with_no_forecast(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, datetime.now(timezone.utc))
        # MSFT was never forecast at all -- must not appear.
        result = tracker.get_covered_symbols(horizon_days=30)
        assert "MSFT" not in result

    def test_filters_by_horizon_days(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        now = datetime.now(timezone.utc)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, now)
        tracker.record_forecasts("GOOG", 10, {MODEL_ARIMA: 100.0}, now)
        assert tracker.get_covered_symbols(horizon_days=30) == ["AAPL"]
        assert tracker.get_covered_symbols(horizon_days=10) == ["GOOG"]
        assert sorted(tracker.get_covered_symbols(horizon_days=None)) == ["AAPL", "GOOG"]

    def test_default_recency_window_excludes_stale_symbol(self, tmp_path):
        """A symbol forecast once, long ago, and never again must NOT read as
        'covered' forever -- that would misrepresent the TRUE ACTIVE forecast
        universe. Default window_days=7 must exclude a 40-day-old forecast."""
        tracker = _make_tracker(tmp_path)
        now = datetime.now(timezone.utc)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, now)
        tracker.record_forecasts("MSFT", 30, {MODEL_ARIMA: 300.0}, _bdays_ago(35))
        result = tracker.get_covered_symbols(horizon_days=30)
        assert result == ["AAPL"]
        assert "MSFT" not in result

    def test_window_days_none_restores_all_time_scan(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        now = datetime.now(timezone.utc)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, now)
        tracker.record_forecasts("MSFT", 30, {MODEL_ARIMA: 300.0}, _bdays_ago(35))
        result = tracker.get_covered_symbols(horizon_days=30, window_days=None)
        assert sorted(result) == ["AAPL", "MSFT"]

    def test_returns_empty_list_when_no_forecasts_exist(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        assert tracker.get_covered_symbols(horizon_days=30) == []

    def test_returns_empty_list_on_db_error(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        tracker._db_path = "/nonexistent/path/db.sqlite"
        # Must degrade to [] (CONSTRAINT #6), never raise.
        assert tracker.get_covered_symbols(horizon_days=30) == []

    def test_shared_connection_still_usable_after_call(self, tmp_path):
        """The as-shipped version closed the tracker's cached connection
        without resetting ``self._conn``, breaking every subsequent call on
        the same instance. A write after a get_covered_symbols() call must
        still succeed."""
        tracker = _make_tracker(tmp_path)
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, datetime.now(timezone.utc))
        tracker.get_covered_symbols(horizon_days=30)
        # Must not raise sqlite3.ProgrammingError: Cannot operate on a closed database.
        tracker.record_forecasts("TSLA", 30, {MODEL_ARIMA: 900.0}, datetime.now(timezone.utc))
        assert sorted(tracker.get_covered_symbols(horizon_days=30)) == ["AAPL", "TSLA"]


# ---------------------------------------------------------------------------
# ForecastingEngine integration
# ---------------------------------------------------------------------------

class TestForecastingEngineIntegration:
    def test_init_accepts_tracker_kwarg(self, tmp_path):
        """ForecastingEngine.__init__ must accept an optional tracker parameter."""
        from forecasting_engine import ForecastingEngine
        tracker = _make_tracker(tmp_path)
        fe = ForecastingEngine(tracker=tracker)
        assert fe._tracker is tracker

    def test_init_default_tracker_is_none(self):
        from forecasting_engine import ForecastingEngine
        fe = ForecastingEngine()
        assert fe._tracker is None

    def test_init_rejects_non_tracker_object(self):
        from forecasting_engine import ForecastingEngine
        fe = ForecastingEngine(tracker="not-a-tracker")
        assert fe._tracker is None


# ---------------------------------------------------------------------------
# _blend_with_skill static method
# ---------------------------------------------------------------------------

class TestBlendWithSkill:
    from forecasting_engine import ForecastingEngine as _FE

    def test_skill_weighted_blend_uses_provided_weights(self):
        from forecasting_engine import ForecastingEngine
        model_forecasts = {"arima": 100.0, "monte_carlo": 110.0}
        skill_weights = {"arima": 0.8, "monte_carlo": 0.2}
        result = ForecastingEngine._blend_with_skill(model_forecasts, skill_weights, "MC", 105.0)
        expected = 100.0 * 0.8 + 110.0 * 0.2
        assert abs(result - expected) < 1e-6

    def test_skill_blend_normalizes_uneven_weights(self):
        from forecasting_engine import ForecastingEngine
        model_forecasts = {"arima": 100.0, "monte_carlo": 110.0}
        # Weights don't sum to 1 — should be normalized
        skill_weights = {"arima": 4.0, "monte_carlo": 1.0}
        result = ForecastingEngine._blend_with_skill(model_forecasts, skill_weights, "MC", 105.0)
        expected = 100.0 * 0.8 + 110.0 * 0.2
        assert abs(result - expected) < 1e-6

    def test_empty_skill_weights_falls_back_to_static(self):
        from forecasting_engine import ForecastingEngine
        # preferred_model=ARIMA and a_res=90 → static path returns arima price
        model_forecasts = {"arima": 90.0, "monte_carlo": 100.0}
        result = ForecastingEngine._blend_with_skill(model_forecasts, {}, "ARIMA", 95.0)
        assert result == 90.0

    def test_no_model_forecasts_returns_current_price(self):
        from forecasting_engine import ForecastingEngine
        result = ForecastingEngine._blend_with_skill({}, {}, "MC", 123.45)
        assert result == 123.45

    def test_skill_weights_restrict_to_known_models(self):
        """Skill weights for models not in model_forecasts are ignored."""
        from forecasting_engine import ForecastingEngine
        model_forecasts = {"arima": 100.0}
        skill_weights = {"arima": 0.5, "cnn_lstm": 0.5}  # cnn_lstm not in forecasts
        result = ForecastingEngine._blend_with_skill(model_forecasts, skill_weights, "MC", 90.0)
        # Only arima contributes → weight normalized to 1.0 → result == arima price
        assert abs(result - 100.0) < 1e-6

    def test_hw_preferred_static_fallback(self):
        from forecasting_engine import ForecastingEngine
        model_forecasts = {"holt_winters": 105.0, "arima": 100.0, "monte_carlo": 110.0}
        result = ForecastingEngine._blend_with_skill(model_forecasts, {}, "HW", 107.0)
        assert result == 105.0


# ---------------------------------------------------------------------------
# Module surface
# ---------------------------------------------------------------------------

class TestModuleSurface:
    def test_all_model_names_contains_eight_entries(self):
        """The original four, plus the zero-cost naive persistence baseline
        (WP6 -- see
        docs/known_issues/forecast_ito_double_correction_and_horizon_units.md),
        plus the published ``blend`` (forecasting rebuild F1), plus the
        shadow ``gated_blend`` (forecasting rebuild F3), plus the
        ``monte_carlo_median`` (2026-11; the blend-eligible MC model since
        2026-12, when ``monte_carlo`` became measurement-only). The three BERT-LLA
        ablation names were removed with BERT-LLA (F4 part 1). ``monte_carlo_t``
        (2026-12) is the measurement-only Student-t Monte Carlo shadow."""
        assert len(ALL_MODEL_NAMES) == 9
        assert "monte_carlo_median" in ALL_MODEL_NAMES
        assert "monte_carlo_t" in ALL_MODEL_NAMES
        assert not set(ALL_MODEL_NAMES) & {"lstm_baseline", "lstm_attention", "bert_lla"}
        assert MODEL_NAIVE in ALL_MODEL_NAMES
        assert MODEL_BLEND in ALL_MODEL_NAMES
        assert "gated_blend" in ALL_MODEL_NAMES

    def test_model_name_constants_are_strings(self):
        for name in ALL_MODEL_NAMES:
            assert isinstance(name, str)

    def test_min_rmse_positive(self):
        assert _MIN_MSE > 0

    def test_forecast_tracker_importable_from_package(self):
        from forecasting import ForecastTracker as FT  # noqa: F401
        assert FT is ForecastTracker


class TestDefaultDbPathResolvesThroughDbConfig:
    """Regression coverage for a real incident: ForecastTracker.__init__ used
    to default db_path to the bare literal "quant_platform.db" (CWD-relative),
    bypassing db_config.resolve_database_url()/settings.LOCAL_DATA_ROOT
    entirely -- every sibling store (data/historical_store.py,
    data/paper_account_store.py, transactions_store.py, ...) resolves through
    that seam, but this one didn't. Confirmed live: with
    FORECAST_SKILL_WEIGHTING_ENABLED=true (a real operator's actual .env),
    main_orchestrator.py's EngineContext.build() constructs a bare
    ForecastTracker() every cycle, so this wrote ~2 million real
    forecast_errors rows to a stray CWD-relative file that never migrated
    alongside the rest of the platform's data when settings.LOCAL_DATA_ROOT
    was introduced -- a live split-brain between the intended shared location
    and this one stray file, undetected until caught by direct inspection.

    Patches ``forecasting.forecast_tracker.resolve_database_url`` (the
    module-top-level binding this module imports at load time, since
    2026-09), NOT ``db_config.resolve_database_url`` -- re-assigning the
    latter after import time would no longer be visible to this module's
    already-bound name. This is also the exact seam
    ``conftest.py::_isolate_forecast_tracker_db_in_tests`` patches to keep
    every OTHER test's bare ``ForecastTracker()`` off the real, shared
    on-disk DB now that main_orchestrator.py/engine/advisory.py/
    pipeline/production_steps.py always construct one regardless of
    FORECAST_SKILL_WEIGHTING_ENABLED."""

    def test_omitted_db_path_resolves_via_resolve_database_url(self, monkeypatch, tmp_path):
        fake_db = str(tmp_path / "resolved.db")
        monkeypatch.setattr(
            "forecasting.forecast_tracker.resolve_database_url", lambda: f"sqlite:///{fake_db}"
        )
        tracker = ForecastTracker()
        assert tracker._db_path == fake_db

    def test_explicit_db_path_still_wins(self, tmp_path):
        explicit = str(tmp_path / "explicit.db")
        tracker = ForecastTracker(db_path=explicit)
        assert tracker._db_path == explicit

    def test_non_sqlite_database_url_falls_back_to_the_historical_literal(self, monkeypatch):
        """This class only ever talks to sqlite (sqlite3.connect(), not
        SQLAlchemy) -- an operator-configured postgresql:// DATABASE_URL
        can't be honored here, so it degrades to the absolute fallback rather
        than raising or silently mis-resolving."""
        monkeypatch.setattr(
            "forecasting.forecast_tracker.resolve_database_url",
            lambda: "postgresql://user:pass@host/db",
        )
        # readonly=True: the fallback path IS the operator's real ledger
        # (settings.LOCAL_DATA_ROOT / "quant_platform.db"). A write-mode
        # tracker would run _ensure_table() -- CREATE/ALTER TABLE -- against
        # it on every run of this test (found in forecasting rebuild F3: it
        # applied F3's gate-column migration to the live DB). Only the
        # resolved path is under test, so never open the file for writing.
        tracker = ForecastTracker(readonly=True)
        from settings import settings
        assert tracker._db_path == str(settings.LOCAL_DATA_ROOT / "quant_platform.db")


class TestGetForecastReliabilityCurve:
    """Tests for get_forecast_reliability_curve() -- distinct from
    evaluation_engine.py's calibration_curve() (conviction-vs-win-rate from
    closed trades, not forecast accuracy)."""

    def _insert_completed_row(
        self, tracker, symbol="AAPL", horizon=30, model="arima",
        forecast_price=100.0, actual_price=100.0,
    ):
        """Record a forecast far enough in the past, then actualize it --
        exercises the real record_forecasts()/update_actuals() API rather
        than raw SQL, matching this file's existing test conventions."""
        forecast_ts = _bdays_ago(horizon + 1)
        tracker.record_forecasts(symbol, horizon, {model: forecast_price}, forecast_ts)
        tracker.update_actuals(symbol, horizon, actual_price, datetime.now(timezone.utc))

    def test_hand_computable_curve(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        # 3 rows with a known +10% realized error (actual > forecast) --
        # (actual - forecast) / actual = (110 - 100) / 110 ~= 0.0909
        for _ in range(3):
            self._insert_completed_row(tracker, forecast_price=100.0, actual_price=110.0)

        curve = tracker.get_forecast_reliability_curve(symbol="AAPL", horizon_days=30, min_per_bin=3)

        assert not curve.empty
        row = curve.iloc[0]
        assert row["model_name"] == "arima"
        assert row["horizon_days"] == 30
        assert row["count"] == 3
        expected_pct_error = (110.0 - 100.0) / 110.0
        assert row["mean_pct_error"] == pytest.approx(expected_pct_error, abs=1e-6)
        assert row["bin_low"] <= expected_pct_error <= row["bin_high"]

    def test_filter_by_symbol(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        for _ in range(3):
            self._insert_completed_row(tracker, symbol="AAPL")
        for _ in range(3):
            self._insert_completed_row(tracker, symbol="MSFT")

        curve = tracker.get_forecast_reliability_curve(symbol="AAPL", min_per_bin=3)
        assert not curve.empty
        # Only AAPL rows contributed -- 3, not 6.
        assert curve["count"].sum() == 3

    def test_filter_by_horizon_days(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        for _ in range(3):
            self._insert_completed_row(tracker, horizon=30)
        for _ in range(3):
            self._insert_completed_row(tracker, horizon=60)

        curve = tracker.get_forecast_reliability_curve(horizon_days=30, min_per_bin=3)
        assert not curve.empty
        assert (curve["horizon_days"] == 30).all()
        assert curve["count"].sum() == 3

    def test_empty_tracker_returns_correct_schema(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        curve = tracker.get_forecast_reliability_curve()
        assert curve.empty
        expected_cols = {"model_name", "horizon_days", "bin_low", "bin_high", "bin_center", "mean_pct_error", "count"}
        assert expected_cols.issubset(set(curve.columns))

    def test_pending_only_rows_return_empty(self, tmp_path):
        """A forecast recorded but never actualized (actual_price IS NULL)
        must not appear in the curve."""
        tracker = _make_tracker(tmp_path)
        tracker.record_forecasts("AAPL", 30, {"arima": 100.0}, datetime.now(timezone.utc))
        curve = tracker.get_forecast_reliability_curve()
        assert curve.empty

    def test_db_error_returns_empty_never_raises(self, tmp_path):
        tracker = _make_tracker(tmp_path)

        def _broken_conn(*a, **kw):
            raise RuntimeError("simulated DB failure")

        tracker._get_conn = _broken_conn
        curve = tracker.get_forecast_reliability_curve()
        assert curve.empty

    def test_sparse_bin_gets_nan_others_unaffected(self, tmp_path):
        """A bin with fewer than min_per_bin rows gets NaN mean_pct_error
        (never fabricated -- CONSTRAINT #4), while a well-populated bin in
        the same result still gets a real value."""
        tracker = _make_tracker(tmp_path)
        # Sparse bin: 1 row with a large positive error (~+40%).
        self._insert_completed_row(tracker, forecast_price=60.0, actual_price=100.0)
        # Well-populated bin: 3 rows with ~0% error.
        for _ in range(3):
            self._insert_completed_row(tracker, forecast_price=100.0, actual_price=100.0)

        curve = tracker.get_forecast_reliability_curve(min_per_bin=3)
        assert not curve.empty

        sparse_row = curve[curve["count"] == 1]
        assert not sparse_row.empty
        assert math.isnan(sparse_row.iloc[0]["mean_pct_error"])

        populated_row = curve[curve["count"] == 3]
        assert not populated_row.empty
        assert not math.isnan(populated_row.iloc[0]["mean_pct_error"])

    def test_count_and_horizon_days_are_int(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        for _ in range(3):
            self._insert_completed_row(tracker, horizon=30)

        curve = tracker.get_forecast_reliability_curve(min_per_bin=3)
        assert not curve.empty
        assert curve["count"].dtype.kind in "iu"
        assert curve["horizon_days"].dtype.kind in "iu"


# ---------------------------------------------------------------------------
# readonly=True — DATABASE-LEVEL read-only tracker
# ---------------------------------------------------------------------------

class TestReadonlyMode:
    def test_reads_data_written_by_a_write_mode_tracker(self, tmp_path):
        db = os.path.join(str(tmp_path), "t.db")
        writer = ForecastTracker(db_path=db)
        _record(writer, symbol="AAPL", horizon=30, arima=100.0)

        reader = ForecastTracker(db_path=db, readonly=True)
        # get_skill_weights needs completed (actualized) rows to return
        # anything nonempty; pending_count is the more direct proof of a read.
        assert reader.pending_count("AAPL", 30) == 1

    def test_write_is_blocked_and_leaves_no_trace(self, tmp_path):
        db = os.path.join(str(tmp_path), "t.db")
        ForecastTracker(db_path=db)  # write-mode: creates the schema first
        reader = ForecastTracker(db_path=db, readonly=True)
        reader.record_forecasts("MSFT", 30, {"arima": 50.0}, datetime.now(timezone.utc))
        writer = ForecastTracker(db_path=db)
        assert writer.pending_count("MSFT", 30) == 0

    def test_degrades_to_empty_on_missing_table(self, tmp_path):
        """No write-mode tracker has ever run -> forecast_errors doesn't exist.
        A readonly instance must degrade gracefully (CONSTRAINT #6), not crash."""
        db = os.path.join(str(tmp_path), "never_written.db")
        open(db, "w").close()
        reader = ForecastTracker(db_path=db, readonly=True)
        assert reader.get_skill_weights("AAPL", 30) == {}
        assert reader.pending_count("AAPL", 30) == 0
        assert reader.completed_count("AAPL", 30) == 0

    def test_construction_skips_ensure_table(self, tmp_path, monkeypatch):
        """readonly=True must not attempt DDL at construction — a read-only
        engine would reject it anyway, and it would fire on every construction."""
        calls = []
        monkeypatch.setattr(
            ForecastTracker, "_ensure_table", lambda self: calls.append("ensure")
        )
        db = os.path.join(str(tmp_path), "t.db")
        ForecastTracker(db_path=db, readonly=True)
        assert calls == []

    def test_readonly_connection_sets_no_journal_mode(self, tmp_path):
        """Regression for the WAL trap (see db_config.create_readonly_db_engine):
        the readonly connection must issue busy_timeout only, never journal_mode
        -- reading a NON-WAL db read-only must not raise."""
        import sqlite3
        db = os.path.join(str(tmp_path), "plain.db")
        conn = sqlite3.connect(db)
        conn.execute(ForecastTracker._TABLE_DDL)
        conn.commit()
        conn.close()
        assert not os.path.exists(db + "-wal")  # confirm non-WAL

        reader = ForecastTracker(db_path=db, readonly=True)
        # Would raise here if the readonly hook issued journal_mode=WAL.
        assert reader.pending_count("AAPL", 30) == 0


# ---------------------------------------------------------------------------
# record_forecasts -- model_bounds (forecast_lower/forecast_upper persistence)
# ---------------------------------------------------------------------------

class TestRecordForecastsModelBounds:
    """``record_forecasts``'s new optional ``model_bounds`` parameter --
    persists a model's published prediction-interval bounds, or NULL/NULL
    when absent/non-finite (CONSTRAINT #4: never a fabricated/partial
    bound)."""

    def test_bounds_persisted_for_recorded_model(self, tmp_path):
        import sqlite3
        from contextlib import closing
        tracker = _make_tracker(tmp_path)
        ts = datetime.now(timezone.utc)
        tracker.record_forecasts(
            "AAPL", 30, {MODEL_MONTE_CARLO: 100.0}, ts,
            model_bounds={MODEL_MONTE_CARLO: (90.0, 110.0)},
        )
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            row = conn.execute(
                "SELECT forecast_lower, forecast_upper FROM forecast_errors WHERE model_name = ?",
                (MODEL_MONTE_CARLO,),
            ).fetchone()
        assert row == (90.0, 110.0)

    def test_model_absent_from_bounds_dict_gets_null(self, tmp_path):
        import sqlite3
        from contextlib import closing
        tracker = _make_tracker(tmp_path)
        ts = datetime.now(timezone.utc)
        tracker.record_forecasts(
            "AAPL", 30, {MODEL_ARIMA: 150.0}, ts,
            model_bounds={MODEL_MONTE_CARLO: (90.0, 110.0)},  # ARIMA isn't a key here
        )
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            row = conn.execute(
                "SELECT forecast_lower, forecast_upper FROM forecast_errors WHERE model_name = ?",
                (MODEL_ARIMA,),
            ).fetchone()
        assert row == (None, None)

    def test_default_model_bounds_none_gets_null_for_every_model(self, tmp_path):
        import sqlite3
        from contextlib import closing
        tracker = _make_tracker(tmp_path)
        ts = datetime.now(timezone.utc)
        # model_bounds omitted entirely -- defaults to None.
        tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0, MODEL_MONTE_CARLO: 152.0}, ts)
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            rows = conn.execute(
                "SELECT forecast_lower, forecast_upper FROM forecast_errors"
            ).fetchall()
        assert rows == [(None, None), (None, None)]

    def test_non_finite_lower_bound_treated_as_absent(self, tmp_path):
        import sqlite3
        from contextlib import closing
        tracker = _make_tracker(tmp_path)
        ts = datetime.now(timezone.utc)
        tracker.record_forecasts(
            "AAPL", 30, {MODEL_MONTE_CARLO: 100.0}, ts,
            model_bounds={MODEL_MONTE_CARLO: (float("nan"), 110.0)},
        )
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            row = conn.execute(
                "SELECT forecast_lower, forecast_upper FROM forecast_errors WHERE model_name = ?",
                (MODEL_MONTE_CARLO,),
            ).fetchone()
        assert row == (None, None)

    def test_non_finite_upper_bound_also_treated_as_absent(self, tmp_path):
        import sqlite3
        from contextlib import closing
        tracker = _make_tracker(tmp_path)
        ts = datetime.now(timezone.utc)
        tracker.record_forecasts(
            "AAPL", 30, {MODEL_MONTE_CARLO: 100.0}, ts,
            model_bounds={MODEL_MONTE_CARLO: (90.0, float("inf"))},
        )
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            row = conn.execute(
                "SELECT forecast_lower, forecast_upper FROM forecast_errors WHERE model_name = ?",
                (MODEL_MONTE_CARLO,),
            ).fetchone()
        assert row == (None, None)

    def test_multiple_models_only_one_carries_bounds(self, tmp_path):
        """Recording several models in one call where only one has bounds --
        only that model's row gets bounds, the others stay NULL/NULL."""
        import sqlite3
        from contextlib import closing
        tracker = _make_tracker(tmp_path)
        ts = datetime.now(timezone.utc)
        tracker.record_forecasts(
            "AAPL", 30,
            {MODEL_ARIMA: 150.0, MODEL_MONTE_CARLO: 152.0, MODEL_HOLT_WINTERS: 148.0},
            ts,
            model_bounds={MODEL_MONTE_CARLO: (140.0, 165.0)},
        )
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            by_model = {
                r[0]: (r[1], r[2])
                for r in conn.execute(
                    "SELECT model_name, forecast_lower, forecast_upper FROM forecast_errors"
                ).fetchall()
            }
        assert by_model[MODEL_MONTE_CARLO] == (140.0, 165.0)
        assert by_model[MODEL_ARIMA] == (None, None)
        assert by_model[MODEL_HOLT_WINTERS] == (None, None)


# ---------------------------------------------------------------------------
# Additive schema migration: forecast_lower/forecast_upper on a pre-existing
# (old, 9-column) forecast_errors table.
# ---------------------------------------------------------------------------

class TestSchemaMigration:
    """``_migrate_add_bound_columns`` -- an old DB (predating
    forecast_lower/forecast_upper) gets the two columns added automatically
    on construction, without losing pre-existing data; a DB that already has
    them is left untouched (idempotent, no 'duplicate column' error)."""

    _OLD_DDL = """
    CREATE TABLE forecast_errors (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol         TEXT    NOT NULL,
        model_name     TEXT    NOT NULL,
        horizon_days   INTEGER NOT NULL,
        forecast_ts    TEXT    NOT NULL,
        forecast_price REAL    NOT NULL,
        actual_price   REAL,
        squared_error  REAL,
        recorded_at    TEXT    NOT NULL
    )
    """

    _NEW_COLUMNS = {
        "id", "symbol", "model_name", "horizon_days", "forecast_ts",
        "forecast_price", "actual_price", "squared_error",
        "forecast_lower", "forecast_upper", "recorded_at",
        "forecast_day", "gate_fallback", "gate_admitted",
        # 2026-11: published-blend composition (blend rows only).
        "blend_models",
        # 2026-11: forecast-ledger honesty (price at origin, unscorable).
        "origin_price", "unscorable_reason",
        # 2026-11-25: Monte Carlo band calibration factor (monte_carlo rows).
        "band_scale",
        # 2026-11-25: the plain due-date share price (price score).
        "actual_price_raw",
        "squared_error_raw",
    }

    def test_migrates_old_schema_preserving_data(self, tmp_path):
        import sqlite3
        from contextlib import closing
        db = os.path.join(str(tmp_path), "old_schema.db")

        # Simulate a pre-existing DB written by an older build of this class.
        raw_conn = sqlite3.connect(db)
        raw_conn.execute(self._OLD_DDL)
        old_ts = (_bdays_ago(40)).isoformat()
        now_iso = datetime.now(timezone.utc).isoformat()
        raw_conn.execute(
            "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
            "forecast_price, actual_price, squared_error, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("AAPL", MODEL_ARIMA, 30, old_ts, 150.0, 160.0, 100.0, now_iso),
        )
        raw_conn.commit()
        raw_conn.close()

        with closing(sqlite3.connect(db)) as pre_check, pre_check:
            pre_cols = {r[1] for r in pre_check.execute("PRAGMA table_info(forecast_errors)").fetchall()}
        assert "forecast_lower" not in pre_cols
        assert "forecast_upper" not in pre_cols

        # (Construction triggers the migration.)
        tracker = ForecastTracker(db_path=db)

        # (b) PRAGMA table_info now shows all 11 columns.
        with closing(sqlite3.connect(db)) as check_conn, check_conn:
            cols = {r[1] for r in check_conn.execute("PRAGMA table_info(forecast_errors)").fetchall()}
        assert cols == self._NEW_COLUMNS

        # (a) the old row's data is intact and readable via get_error_by_model
        # and direct SQL.
        rows = tracker.get_error_by_model("AAPL", 30, window_days=180)
        assert len(rows) == 1
        assert rows[0]["model_name"] == MODEL_ARIMA
        assert rows[0]["rmse"] == pytest.approx(10.0, abs=1e-6)  # sqrt(100)

        with closing(sqlite3.connect(db)) as check_conn, check_conn:
            old_row = check_conn.execute(
                "SELECT symbol, forecast_price, actual_price, forecast_lower, forecast_upper "
                "FROM forecast_errors WHERE model_name = ?",
                (MODEL_ARIMA,),
            ).fetchone()
        assert old_row[0] == "AAPL"
        assert old_row[1] == pytest.approx(150.0)
        assert old_row[2] == pytest.approx(160.0)
        assert old_row[3] is None  # new column, backfilled NULL for the old row
        assert old_row[4] is None

        # (c) a NEW record_forecasts(..., model_bounds=...) call against this
        # migrated tracker correctly persists bounds.
        ts = datetime.now(timezone.utc)
        tracker.record_forecasts(
            "MSFT", 30, {MODEL_MONTE_CARLO: 300.0}, ts,
            model_bounds={MODEL_MONTE_CARLO: (290.0, 310.0)},
        )
        with closing(sqlite3.connect(db)) as check_conn, check_conn:
            new_row = check_conn.execute(
                "SELECT forecast_lower, forecast_upper FROM forecast_errors WHERE symbol = 'MSFT'"
            ).fetchone()
        assert new_row == (290.0, 310.0)

    def test_second_construction_against_already_migrated_db_is_a_noop(self, tmp_path):
        """A DB that already has the new columns (the normal case, e.g. a
        second ForecastTracker instance in the same process) must not raise
        (no 'duplicate column name' error) and leaves the schema untouched."""
        import sqlite3
        from contextlib import closing
        db = os.path.join(str(tmp_path), "already_new.db")
        ForecastTracker(db_path=db)  # first construction -> fresh 11-column schema

        # Second construction against the SAME already-migrated db.
        tracker2 = ForecastTracker(db_path=db)

        with closing(sqlite3.connect(db)) as conn, conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(forecast_errors)").fetchall()}
        assert cols == self._NEW_COLUMNS

        # tracker2 remains fully usable.
        tracker2.record_forecasts("AAPL", 30, {MODEL_ARIMA: 100.0}, datetime.now(timezone.utc))
        assert tracker2.pending_count("AAPL", 30) == 1


# ---------------------------------------------------------------------------
# coverage_report
# ---------------------------------------------------------------------------

class TestCoverageReport:
    """``coverage_report`` -- empirical coverage of a model's published
    prediction interval against its nominal (e.g. 90%) coverage."""

    def _record_and_actualize(
        self, tracker, symbol, horizon, actual, bounds=(95.0, 105.0),
        model=MODEL_MONTE_CARLO, forecast_price=100.0,
    ):
        """Record one forecast far enough in the past to be immediately due,
        then actualize it against a caller-controlled ``actual`` price --
        one row at a time, so each row can carry a distinct realized price
        (update_actuals stamps every PENDING row for a symbol+horizon with
        the same actual_price in one call)."""
        ts = _bdays_ago(horizon + 5)
        tracker.record_forecasts(symbol, horizon, {model: forecast_price}, ts, model_bounds={model: bounds})
        tracker.update_actuals(symbol, horizon, actual, datetime.now(timezone.utc))

    def test_hand_computed_six_of_eight_inside(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        horizon = 30
        inside = [100.0, 96.0, 104.0, 95.0, 105.0, 101.0]  # 95/105 boundary is inclusive
        outside = [80.0, 120.0]
        for actual in inside + outside:
            self._record_and_actualize(tracker, "AAPL", horizon, actual)

        report = tracker.coverage_report("AAPL", horizon, window_days=180, min_obs=5)
        assert report["n"] == 8
        assert report["reason"] is None
        assert report["empirical_coverage"] == pytest.approx(0.75)
        assert report["nominal_coverage"] == MC_NOMINAL_COVERAGE
        assert report["symbol"] == "AAPL"
        assert report["horizon_days"] == horizon
        assert report["model_name"] == MODEL_MONTE_CARLO

    def test_below_min_obs_returns_none_with_honest_reason(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        horizon = 30
        for actual in (100.0, 101.0, 99.0):  # only 3, below default min_obs=5
            self._record_and_actualize(tracker, "AAPL", horizon, actual)

        report = tracker.coverage_report("AAPL", horizon, window_days=180)
        assert report["n"] == 3
        assert report["empirical_coverage"] is None
        assert report["reason"]
        assert "3" in report["reason"]

    def test_other_model_rows_never_counted(self, tmp_path):
        """arima rows (which never publish bounds) must never leak into a
        monte_carlo coverage_report call -- asserted explicitly (via a
        distinguishing n), not merely assumed from the NULL-bounds filter."""
        tracker = _make_tracker(tmp_path)
        horizon = 30
        for actual in (100.0, 101.0, 99.0, 102.0, 98.0):
            ts = _bdays_ago(horizon + 5)
            tracker.record_forecasts("AAPL", horizon, {MODEL_ARIMA: 100.0}, ts)
            tracker.update_actuals("AAPL", horizon, actual, datetime.now(timezone.utc))
        for actual in (100.0, 101.0, 99.0):
            self._record_and_actualize(tracker, "AAPL", horizon, actual)

        report = tracker.coverage_report("AAPL", horizon, window_days=180, min_obs=3)
        assert report["n"] == 3  # not 8 -- the 5 arima rows never counted
        assert report["empirical_coverage"] == pytest.approx(1.0)

    def test_pending_row_excluded(self, tmp_path):
        """A pending row (bounds present, actual_price still NULL) must not
        count -- only actualized rows do."""
        tracker = _make_tracker(tmp_path)
        horizon = 30
        for actual in (100.0, 101.0, 99.0, 102.0, 98.0):
            self._record_and_actualize(tracker, "AAPL", horizon, actual)
        tracker.record_forecasts(
            "AAPL", horizon, {MODEL_MONTE_CARLO: 100.0}, datetime.now(timezone.utc),
            model_bounds={MODEL_MONTE_CARLO: (95.0, 105.0)},
        )
        report = tracker.coverage_report("AAPL", horizon, window_days=180, min_obs=5)
        assert report["n"] == 5  # the pending row excluded

    def test_window_excludes_old_rows(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        import sqlite3
        from contextlib import closing
        old_ts = (_bdays_ago(90)).isoformat()
        now_iso = datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(tracker._db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
                "forecast_price, actual_price, squared_error, forecast_lower, forecast_upper, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("AAPL", MODEL_MONTE_CARLO, 30, old_ts, 100.0, 100.0, 0.0, 95.0, 105.0, now_iso),
            )
            conn.commit()
        report = tracker.coverage_report("AAPL", 30, window_days=60, min_obs=1)
        assert report["n"] == 0
        assert report["empirical_coverage"] is None

    def test_db_error_degrades_honestly(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        tracker._db_path = "/nonexistent/path/db.sqlite"
        report = tracker.coverage_report("AAPL", 30)
        assert report["n"] == 0
        assert report["empirical_coverage"] is None
        assert report["reason"] == "error"


# ---------------------------------------------------------------------------
# interval_score_stats
# ---------------------------------------------------------------------------

class TestIntervalScoreStats:
    """``interval_score_stats`` -- mean Gneiting & Raftery (2007) interval
    score for a model's published prediction interval."""

    def _record_and_actualize(self, tracker, symbol, horizon, actual, bounds, model=MODEL_MONTE_CARLO, forecast_price=100.0):
        ts = _bdays_ago(horizon + 5)
        tracker.record_forecasts(symbol, horizon, {model: forecast_price}, ts, model_bounds={model: bounds})
        tracker.update_actuals(symbol, horizon, actual, datetime.now(timezone.utc))

    def test_hand_computed_mixed_inside_and_outside(self, tmp_path):
        """alpha=0.10 -> 2/alpha = 20.

        Row 1 (inside):     l=95, u=105, y=100 -> score = (105-95) = 10
        Row 2 (above upper): l=95, u=105, y=115 -> score = 10 + 20*(115-105) = 210
        Row 3 (below lower): l=95, u=105, y=85  -> score = 10 + 20*(95-85)  = 210
        mean = (10 + 210 + 210) / 3 = 430/3
        """
        tracker = _make_tracker(tmp_path)
        horizon = 30
        bounds = (95.0, 105.0)
        for actual in (100.0, 115.0, 85.0):
            self._record_and_actualize(tracker, "AAPL", horizon, actual, bounds)

        result = tracker.interval_score_stats("AAPL", horizon, window_days=180, min_obs=3)
        assert result["n"] == 3
        assert result["reason"] is None
        assert result["mean_interval_score"] == pytest.approx(430.0 / 3.0, rel=1e-6)
        assert result["alpha"] == MC_INTERVAL_ALPHA
        assert result["symbol"] == "AAPL"
        assert result["horizon_days"] == horizon
        assert result["model_name"] == MODEL_MONTE_CARLO

    def test_below_min_obs_returns_none_with_honest_reason(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        horizon = 30
        for actual in (100.0, 101.0):  # below default min_obs=5
            self._record_and_actualize(tracker, "AAPL", horizon, actual, (95.0, 105.0))

        result = tracker.interval_score_stats("AAPL", horizon, window_days=180)
        assert result["n"] == 2
        assert result["mean_interval_score"] is None
        assert result["reason"]

    def test_alpha_zero_is_invalid_regardless_of_history(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        horizon = 30
        for actual in (100.0, 101.0, 99.0, 102.0, 98.0, 103.0):  # plenty of history
            self._record_and_actualize(tracker, "AAPL", horizon, actual, (95.0, 105.0))

        result = tracker.interval_score_stats("AAPL", horizon, window_days=180, alpha=0.0)
        assert result["reason"] == "invalid_alpha"
        assert result["mean_interval_score"] is None
        assert result["n"] == 6  # rows were found; alpha is what's invalid, not the history

    def test_negative_alpha_is_invalid(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        horizon = 30
        for actual in (100.0, 101.0, 99.0, 102.0, 98.0, 103.0):
            self._record_and_actualize(tracker, "AAPL", horizon, actual, (95.0, 105.0))

        result = tracker.interval_score_stats("AAPL", horizon, window_days=180, alpha=-0.1)
        assert result["reason"] == "invalid_alpha"
        assert result["mean_interval_score"] is None

    def test_db_error_degrades_honestly(self, tmp_path):
        tracker = _make_tracker(tmp_path)
        tracker._db_path = "/nonexistent/path/db.sqlite"
        result = tracker.interval_score_stats("AAPL", 30)
        assert result["n"] == 0
        assert result["mean_interval_score"] is None
        assert result["reason"] == "error"


# ---------------------------------------------------------------------------
# compute_coverage_and_interval_score -- the pure function directly (no
# DB/tracker involved). Proves coverage_report/interval_score_stats are thin,
# correct wrappers around this shared formula, not reimplementing/diverging
# from it.
# ---------------------------------------------------------------------------

class TestComputeCoverageAndIntervalScore:
    def test_empty_sequence_returns_none_none(self):
        assert compute_coverage_and_interval_score([], alpha=0.10) == (None, None)

    def test_non_positive_alpha_returns_none_none_regardless_of_rows(self):
        rows = [(100.0, 95.0, 105.0), (120.0, 95.0, 105.0)]
        assert compute_coverage_and_interval_score(rows, alpha=0.0) == (None, None)
        assert compute_coverage_and_interval_score(rows, alpha=-1.0) == (None, None)

    def test_matches_coverage_reports_hand_computed_case(self):
        """Same 8-row (6 inside / 2 outside) case as
        TestCoverageReport::test_hand_computed_six_of_eight_inside, proving
        the tracker method doesn't diverge from this pure formula."""
        rows = [
            (100.0, 95.0, 105.0), (96.0, 95.0, 105.0), (104.0, 95.0, 105.0),
            (95.0, 95.0, 105.0), (105.0, 95.0, 105.0), (101.0, 95.0, 105.0),
            (80.0, 95.0, 105.0), (120.0, 95.0, 105.0),
        ]
        coverage, _ = compute_coverage_and_interval_score(rows, alpha=0.10)
        assert coverage == pytest.approx(0.75)

    def test_matches_interval_score_stats_hand_computed_case(self):
        """Same 3-row case as
        TestIntervalScoreStats::test_hand_computed_mixed_inside_and_outside,
        proving the tracker method doesn't diverge from this pure formula."""
        rows = [(100.0, 95.0, 105.0), (115.0, 95.0, 105.0), (85.0, 95.0, 105.0)]
        coverage, mean_score = compute_coverage_and_interval_score(rows, alpha=0.10)
        assert coverage == pytest.approx(1.0 / 3.0)
        assert mean_score == pytest.approx(430.0 / 3.0, rel=1e-6)


# ---------------------------------------------------------------------------
# TestCoverageWithKnownGroundTruth -- the audit's explicit statistical ask:
# "a coverage test that fails when the 90% band's empirical coverage leaves
# a tolerance band on synthetic data with known ground truth."
# ---------------------------------------------------------------------------

class TestCoverageWithKnownGroundTruth:
    """Generates N=500 draws from a KNOWN normal distribution with a KNOWN,
    analytically-computable 90% interval, then proves ``coverage_report``:
    (1) reports ~0.90 empirical coverage for the CORRECTLY-calibrated band,
        within a statistically-sound tolerance, and
    (2) reports something clearly different (~0.6827, the true 2-tailed
        1-sigma coverage of a normal) for a DELIBERATELY too-narrow band on
        the SAME draws -- proving the test genuinely discriminates a
        correctly-calibrated interval from a miscalibrated one, not just
        "any coverage_report call returns a number".

    Tolerance justification: the normal approximation to the binomial gives
    a standard error of sqrt(0.90*0.10/500) ~= 0.0134 for the true-coverage
    case. A tolerance of 0.05 around 0.90 is a ~3.7-sigma margin -- this is
    a FIXED-seed synthetic sample (not resampled per test run), so there is
    no run-to-run flakiness at all; the margin is chosen wide enough that
    the test would still pass under a different seed almost surely, while
    remaining tight enough to fail loudly on a genuine implementation defect
    (e.g. an inclusive/exclusive boundary bug, or scoring against the wrong
    column) rather than merely on sampling noise.
    """

    N = 500
    LOC = 100.0
    SCALE = 10.0
    SEED = 20260906

    def _draws(self) -> np.ndarray:
        rng = np.random.default_rng(self.SEED)
        return rng.normal(loc=self.LOC, scale=self.SCALE, size=self.N)

    def _record_and_actualize_all(self, tracker, symbol, horizon, bounds, draws):
        ts = _bdays_ago(horizon + 10)
        for actual in draws:
            tracker.record_forecasts(
                symbol, horizon, {MODEL_MONTE_CARLO: self.LOC}, ts,
                model_bounds={MODEL_MONTE_CARLO: bounds},
            )
            tracker.update_actuals(symbol, horizon, float(actual), datetime.now(timezone.utc))

    def test_correctly_calibrated_90pct_band_within_tolerance(self, tmp_path):
        from scipy.stats import norm

        tracker = _make_tracker(tmp_path)
        draws = self._draws()
        lo = float(norm.ppf(0.05, self.LOC, self.SCALE))
        hi = float(norm.ppf(0.95, self.LOC, self.SCALE))
        horizon = 5
        self._record_and_actualize_all(tracker, "GTNORM", horizon, (lo, hi), draws)

        report = tracker.coverage_report("GTNORM", horizon, window_days=60, min_obs=5)
        assert report["n"] == self.N
        assert report["reason"] is None
        assert report["empirical_coverage"] is not None
        assert abs(report["empirical_coverage"] - 0.90) < 0.05

    def test_miscalibrated_1sigma_band_falls_outside_tolerance(self, tmp_path):
        """The SAME synthetic draws, scored against a deliberately too-narrow
        +/-1-standard-deviation band instead of the true 90% interval, must
        land OUTSIDE the tolerance band around 0.90 -- proving the coverage
        measurement genuinely discriminates calibration quality."""
        tracker = _make_tracker(tmp_path)
        draws = self._draws()
        lo, hi = self.LOC - self.SCALE, self.LOC + self.SCALE  # +/-1 sigma, NOT the true 90% band
        horizon = 5
        self._record_and_actualize_all(tracker, "GTNARROW", horizon, (lo, hi), draws)

        report = tracker.coverage_report("GTNARROW", horizon, window_days=60, min_obs=5)
        assert report["n"] == self.N
        assert report["empirical_coverage"] is not None
        # Must NOT read as well-calibrated against the 90% nominal target.
        assert abs(report["empirical_coverage"] - 0.90) > 0.05
        # And it should land close to the true ~68.27% two-tailed 1-sigma
        # coverage of a normal distribution.
        assert abs(report["empirical_coverage"] - 0.6827) < 0.05


# ---------------------------------------------------------------------------
# 2026-11 forecast-ledger honesty: minimum scorable ORIGIN price, stored-bar
# scoring of any symbol, matched-subset comparison.
# ---------------------------------------------------------------------------

from contextlib import closing as _closing  # noqa: E402
import sqlite3 as _sqlite3  # noqa: E402

from forecasting.forecast_tracker import (  # noqa: E402
    MIN_SCORABLE_ORIGIN_PRICE,
    MODEL_MONTE_CARLO_MEDIAN,
    NON_BLEND_MODEL_NAMES,
    UNSCORABLE_ORIGIN_BELOW_MIN,
    scorable_rows_sql,
)


def _raw_row(db, symbol, model, h, ts, price, actual=None, day=None, origin=None):
    """Insert one ledger row directly (a legacy row: no origin unless given)."""
    se = None if actual is None else (actual - price) ** 2
    with _closing(_sqlite3.connect(db)) as conn, conn:
        cur = conn.execute(
            """INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts,
                   forecast_price, actual_price, squared_error, recorded_at, forecast_day,
                   origin_price)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (symbol, model, h, ts, price, actual, se, ts, day, origin),
        )
        return int(cur.lastrowid)


def _col(db, row_id, col):
    with _closing(_sqlite3.connect(db)) as conn:
        return conn.execute(f"SELECT {col} FROM forecast_errors WHERE id = ?", (row_id,)).fetchone()[0]


def _days_ago(n):
    return _bdays_ago(n)


class TestMinScorableOriginPrice:
    def test_constant_is_one_dollar_and_mc_mean_model_is_measurement_only(self):
        """Since the 2026-12 forecast review the Monte Carlo MEAN
        (``monte_carlo``) is the measurement-only row and the median is
        blend-eligible (2026-11..12 it was the other way round)."""
        assert MIN_SCORABLE_ORIGIN_PRICE == 1.0
        assert MODEL_MONTE_CARLO in NON_BLEND_MODEL_NAMES
        assert MODEL_MONTE_CARLO_MEDIAN not in NON_BLEND_MODEL_NAMES
        # Never in the skill arithmetic: a mature mean row changes nothing.
        w = compute_skill_weights_from_stats(
            {MODEL_ARIMA: (40, 1.0), MODEL_MONTE_CARLO: (40, 0.0001)}, 30,
        )
        assert w == {MODEL_ARIMA: 1.0}

    def test_sub_dollar_origin_rows_are_marked_at_record_time_and_never_scored(self, tmp_path):
        t = _make_tracker(tmp_path)
        t.record_forecasts("PENY", 30, {MODEL_ARIMA: 0.6, MODEL_NAIVE: 0.5}, _days_ago(40))
        with _closing(_sqlite3.connect(t._db_path)) as conn:
            rows = conn.execute(
                "SELECT model_name, origin_price, unscorable_reason FROM forecast_errors"
            ).fetchall()
        assert {r[0] for r in rows} == {MODEL_ARIMA, MODEL_NAIVE}
        assert all(r[1] == pytest.approx(0.5) and r[2] == UNSCORABLE_ORIGIN_BELOW_MIN for r in rows)
        # Matured: the realized close is kept but there is no error (never
        # 0.0), the rows are not deleted, not pending, and absent from the
        # reporting aggregates.
        assert t.update_actuals("PENY", 30, 0.55, datetime.now(timezone.utc)) == 0
        with _closing(_sqlite3.connect(t._db_path)) as conn:
            got = conn.execute(
                "SELECT actual_price, squared_error FROM forecast_errors").fetchall()
        assert got == [(0.55, None), (0.55, None)]
        assert t.pending_count("PENY", 30) == 0
        assert t.completed_count("PENY", 30, window_days=365) == 0
        assert t.get_error_by_model("PENY", 30, window_days=365) == []

    def test_exactly_one_dollar_is_scorable(self, tmp_path):
        t = _make_tracker(tmp_path)
        t.record_forecasts("ONE", 30, {MODEL_ARIMA: 1.1, MODEL_NAIVE: 1.0}, _days_ago(40))
        with _closing(_sqlite3.connect(t._db_path)) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM forecast_errors WHERE unscorable_reason IS NOT NULL"
            ).fetchone()[0] == 0
        assert t.update_actuals("ONE", 30, 1.2, datetime.now(timezone.utc)) == 2

    def test_explicit_origin_price_overrides_naive_default(self, tmp_path):
        t = _make_tracker(tmp_path)
        t.record_forecasts("X", 30, {MODEL_ARIMA: 5.0}, _days_ago(40), origin_price=0.2)
        with _closing(_sqlite3.connect(t._db_path)) as conn:
            origin, reason = conn.execute(
                "SELECT origin_price, unscorable_reason FROM forecast_errors").fetchone()
        assert origin == pytest.approx(0.2) and reason == UNSCORABLE_ORIGIN_BELOW_MIN

    def test_unknown_origin_keeps_todays_treatment(self, tmp_path):
        """No naive row, no origin value, no bars: nothing is known, so the
        row is scored exactly as before (never excluded on a guess)."""
        t = _make_tracker(tmp_path)
        t.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, _days_ago(40))
        assert t.update_actuals("AAPL", 30, 160.0, datetime.now(timezone.utc)) == 1
        assert t.get_error_by_model("AAPL", 30, window_days=365)[0]["rmse"] == pytest.approx(10.0)

    def test_legacy_pending_row_with_same_cycle_sub_dollar_naive_is_marked(self, tmp_path):
        t = _make_tracker(tmp_path)
        ts = _days_ago(40).isoformat()
        rid = _raw_row(t._db_path, "OLDP", MODEL_ARIMA, 30, ts, 0.9)
        nid = _raw_row(t._db_path, "OLDP", MODEL_NAIVE, 30, ts, 0.4)
        assert t.update_actuals("OLDP", 30, 0.5, datetime.now(timezone.utc)) == 0
        for r in (rid, nid):
            assert _col(t._db_path, r, "unscorable_reason") == UNSCORABLE_ORIGIN_BELOW_MIN
            assert _col(t._db_path, r, "actual_price") == pytest.approx(0.5)  # realized close kept
            assert _col(t._db_path, r, "squared_error") is None  # never an error

    def test_legacy_pending_row_classified_from_stored_bar_when_no_naive(self, tmp_path):
        """Rows predating naive recording: the last stored close STRICTLY
        BEFORE the forecast day (here 07-31, not 08-03's own close) stands in
        for the origin price (classification only, never written back)."""
        t = _make_tracker(tmp_path)
        made = datetime(2026, 8, 3, 15, 0, tzinfo=timezone.utc)
        rid = _raw_row(t._db_path, "OTC", MODEL_ARIMA, 10, made.isoformat(), 0.05)
        bars = pd.DataFrame({"Close": [0.04, 0.05, 0.06]},
                            index=pd.to_datetime(["2026-07-31", "2026-08-03", "2026-08-17"]))
        as_of = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
        assert t.update_actuals("OTC", 10, None, as_of, bars=bars) == 0
        assert _col(t._db_path, rid, "unscorable_reason") == UNSCORABLE_ORIGIN_BELOW_MIN
        assert _col(t._db_path, rid, "origin_price") is None
        assert _col(t._db_path, rid, "actual_price") == pytest.approx(0.06)
        assert _col(t._db_path, rid, "squared_error") is None

    def test_scored_rows_get_same_cycle_origin_written_back(self, tmp_path):
        t = _make_tracker(tmp_path)
        ts = _days_ago(40).isoformat()
        rid = _raw_row(t._db_path, "OK", MODEL_ARIMA, 30, ts, 101.0)
        _raw_row(t._db_path, "OK", MODEL_NAIVE, 30, ts, 100.0)
        assert t.update_actuals("OK", 30, 105.0, datetime.now(timezone.utc)) == 2
        assert _col(t._db_path, rid, "origin_price") == pytest.approx(100.0)
        assert _col(t._db_path, rid, "actual_price") == pytest.approx(105.0)

    def test_already_scored_sub_dollar_rows_marked_and_excluded_everywhere(self, tmp_path):
        """Rows scored before the rule existed: plan_unscorable_scored finds
        them, mark_unscorable NULLs the error (keeps the realized close, never
        deletes), and every aggregate stops counting them."""
        t = _make_tracker(tmp_path)
        db = t._db_path
        ts = _days_ago(40).isoformat()
        bad = [_raw_row(db, "SUB", m, 30, ts, p, actual=0.3)
               for m, p in ((MODEL_ARIMA, 0.9), (MODEL_MONTE_CARLO, 0.8))]
        bad.append(_raw_row(db, "SUB", MODEL_NAIVE, 30, ts, 0.5, actual=0.3))
        assert t.get_error_by_model("SUB", 30, window_days=365) != []
        weights_before = t.get_skill_weights("SUB", 30, min_obs=1)
        assert weights_before

        plan = t.plan_unscorable_scored("SUB")
        assert set(plan) == set(bad)
        assert {v[3] for v in plan.values()} == {"naive_same_cycle"}
        assert t.mark_unscorable(plan.keys()) == 3
        assert t.mark_unscorable(plan.keys()) == 0  # idempotent
        for r in bad:
            assert _col(db, r, "squared_error") is None
            assert _col(db, r, "actual_price") == pytest.approx(0.3)
            assert _col(db, r, "unscorable_reason") == UNSCORABLE_ORIGIN_BELOW_MIN
        with _closing(_sqlite3.connect(db)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM forecast_errors").fetchone()[0] == 3
        assert t.get_error_by_model("SUB", 30, window_days=365) == []
        # The blend-weight read is deliberately unchanged (published values).
        assert t.get_skill_weights("SUB", 30, min_obs=1) == weights_before
        assert t.completed_count("SUB", 30, window_days=365) == 0
        assert t.get_forecast_reliability_curve(symbol="SUB").empty
        assert t.skill_vs_naive(30, 365, symbol="SUB")["models"] == {}
        assert t.plan_unscorable_scored("SUB") == {}

    def test_sub_dollar_rows_do_not_move_a_normal_symbols_numbers(self, tmp_path):
        t = _make_tracker(tmp_path)
        db = t._db_path
        ts = _days_ago(40).isoformat()
        _raw_row(db, "AAPL", MODEL_ARIMA, 30, ts, 150.0, actual=160.0, origin=150.0)
        before = t.get_error_by_model("AAPL", 30, window_days=365)
        _raw_row(db, "SUB", MODEL_ARIMA, 30, ts, 0.9, actual=0.1, origin=0.5)
        assert t.get_error_by_model("AAPL", 30, window_days=365) == before
        # a sub-$1 origin with no reason yet is still excluded by the origin_price term
        assert t.get_error_by_model("SUB", 30, window_days=365) == []

    def test_scorable_sql_degrades_on_unmigrated_ledger(self):
        assert scorable_rows_sql(set()) == ""
        assert "unscorable_reason IS NULL" in scorable_rows_sql({"unscorable_reason"})
        assert scorable_rows_sql({"origin_price", "unscorable_reason"}, "fe").count("fe.") == 3

    def test_readonly_tracker_on_premigration_ledger_still_plans(self, tmp_path):
        """A read-only reader (the dry run, the API) on a ledger the daemon has
        not migrated yet: no origin/unscorable columns, queries still run."""
        db = os.path.join(str(tmp_path), "old.db")
        with _closing(_sqlite3.connect(db)) as conn, conn:
            conn.execute(TestSchemaMigration._OLD_DDL)
            conn.execute(
                "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
                "forecast_price, recorded_at) VALUES ('AAPL', 'arima', 10, ?, 100.0, 'x')",
                (datetime(2026, 8, 3, 15, tzinfo=timezone.utc).isoformat(),),
            )
        ro = ForecastTracker(db_path=db, readonly=True)
        bars = pd.DataFrame({"Close": [101.0]}, index=pd.to_datetime(["2026-08-17"]))
        plan = ro.plan_actuals("AAPL", [10], datetime(2026, 11, 2, 15, tzinfo=timezone.utc), bars=bars)
        assert list(plan["score"].values()) == [101.0]
        assert ro.plan_unscorable_scored("AAPL") == {}
        assert ro.pending_count("AAPL", 10) == 1


class TestScoreFromExplicitBars:
    """update_actuals(..., bars=...) scores ANY symbol (one that has left the
    universe included) from bars the caller supplies, whatever the due-date
    lookup flag says, and never invents a price for a missing due date."""

    def test_departed_symbol_scored_from_given_bars_with_lookup_flag_off(self, tmp_path):
        t = _make_tracker(tmp_path)
        made = datetime(2026, 10, 1, 15, 0, tzinfo=timezone.utc)  # due Thu 10-15 (h=10)
        t.record_forecasts("GONE", 10, {MODEL_ARIMA: 50.0, MODEL_NAIVE: 48.0}, made)
        bars = pd.DataFrame({"Close": [48.0, 52.0]}, index=pd.to_datetime(["2026-10-01", "2026-10-15"]))
        n = t.update_actuals("GONE", 10, None, datetime(2026, 11, 2, 15, tzinfo=timezone.utc), bars=bars)
        assert n == 2
        with _closing(_sqlite3.connect(t._db_path)) as conn:
            got = dict(conn.execute("SELECT model_name, actual_price FROM forecast_errors").fetchall())
        assert got == {MODEL_ARIMA: 52.0, MODEL_NAIVE: 52.0}

    def test_missing_due_date_bar_stays_pending(self, tmp_path):
        t = _make_tracker(tmp_path)
        made = datetime(2026, 10, 1, 15, 0, tzinfo=timezone.utc)  # due 10-15
        t.record_forecasts("GONE", 10, {MODEL_ARIMA: 50.0}, made)
        # The stored bars stop before the due date (the symbol stopped being fetched).
        bars = pd.DataFrame({"Close": [48.0]}, index=pd.to_datetime(["2026-10-01"]))
        as_of = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
        plan = t.plan_actuals("GONE", 10, as_of, bars=bars)
        assert plan["score"] == {} and len(plan["waiting"]) == 1
        assert t.update_actuals("GONE", 10, 99.0, as_of, bars=bars) == 0
        assert t.pending_count("GONE", 10) == 1

    def test_empty_bars_never_fall_back_to_a_live_fetch(self, tmp_path, monkeypatch):
        t = _make_tracker(tmp_path)
        t.record_forecasts("GONE", 10, {MODEL_ARIMA: 50.0}, datetime(2026, 10, 1, 15, tzinfo=timezone.utc))
        import data.historical_store as hs

        def _boom(*a, **k):
            raise AssertionError("HistoricalStore must not be constructed when bars are given")

        monkeypatch.setattr(hs, "HistoricalStore", _boom)
        empty = pd.DataFrame(columns=["Close"])
        as_of = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
        assert t.update_actuals("GONE", 10, 99.0, as_of, bars=empty) == 0
        assert t.pending_count("GONE", 10) == 1

    def test_no_fallback_price_means_nothing_scored_when_lookup_off(self, tmp_path):
        t = _make_tracker(tmp_path)
        t.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, _days_ago(40))
        assert t.update_actuals("AAPL", 30, None, datetime.now(timezone.utc)) == 0
        assert t.update_actuals("AAPL", 30, float("nan"), datetime.now(timezone.utc)) == 0
        assert t.pending_count("AAPL", 30) == 1


class TestMatchedSkillVsNaive:
    """Models compared on ONE matched set of (symbol, day) rows."""

    @staticmethod
    def _ts(d):
        return (datetime.now(timezone.utc) - timedelta(days=60 + d)).replace(microsecond=0)

    def _seed(self, db, model, days, err):
        """Matured rows for ``model`` on the given day offsets:
        forecast = actual * exp(err)."""
        for d in days:
            ts = self._ts(d)
            _raw_row(db, "AAA", model, 10, ts.isoformat(), 100.0 * math.exp(err), actual=100.0,
                     day=eastern_trading_day(ts), origin=100.0 * math.exp(0.1))

    def _naive(self, db, days):
        """Naive rows: price at origin = 100 * exp(0.1), so naive's
        |log error| is exactly 0.1."""
        for d in days:
            ts = self._ts(d)
            _raw_row(db, "AAA", MODEL_NAIVE, 10, ts.isoformat(), 100.0 * math.exp(0.1), actual=100.0,
                     day=eastern_trading_day(ts), origin=100.0 * math.exp(0.1))

    def test_only_common_days_are_scored(self, tmp_path):
        t = _make_tracker(tmp_path)
        db = t._db_path
        self._naive(db, range(6))
        self._seed(db, MODEL_ARIMA, [0, 1, 2, 3], 0.05)        # days 0-3
        self._seed(db, MODEL_MONTE_CARLO, [2, 3, 4, 5], 0.02)  # days 2-5
        own = t.skill_vs_naive(10, 365)["models"]
        assert own[MODEL_ARIMA]["n"] == 4 and own[MODEL_MONTE_CARLO]["n"] == 4
        m = t.matched_skill_vs_naive(10, 365)
        assert m["models_compared"] == [MODEL_ARIMA, MODEL_MONTE_CARLO]
        assert m["n_common_days"] == 2
        assert m["models"][MODEL_ARIMA]["n"] == 2
        assert m["models"][MODEL_MONTE_CARLO]["n"] == 2
        assert m["models"][MODEL_ARIMA]["median_abs_log_error"] == pytest.approx(0.05)
        assert m["models"][MODEL_ARIMA]["naive_median_abs_log_error"] == pytest.approx(0.1)
        assert m["matured_days_by_model"] == {MODEL_ARIMA: 4, MODEL_MONTE_CARLO: 4}

    def test_sparse_model_excluded_by_default_but_comparable_explicitly(self, tmp_path):
        t = _make_tracker(tmp_path)
        db = t._db_path
        self._naive(db, range(6))
        self._seed(db, MODEL_ARIMA, range(6), 0.05)
        self._seed(db, MODEL_MONTE_CARLO_MEDIAN, [5], 0.01)
        m = t.matched_skill_vs_naive(10, 365)
        assert m["models_compared"] == [MODEL_ARIMA]
        assert MODEL_MONTE_CARLO_MEDIAN in m["excluded_models"]
        assert m["n_common_days"] == 6
        m2 = t.matched_skill_vs_naive(10, 365, models=[MODEL_ARIMA, MODEL_MONTE_CARLO_MEDIAN])
        assert m2["n_common_days"] == 1
        assert set(m2["models"]) == {MODEL_ARIMA, MODEL_MONTE_CARLO_MEDIAN}

    def test_explicit_model_without_rows_is_an_honest_empty(self, tmp_path):
        t = _make_tracker(tmp_path)
        self._naive(t._db_path, range(3))
        self._seed(t._db_path, MODEL_ARIMA, range(3), 0.05)
        m = t.matched_skill_vs_naive(10, 365, models=[MODEL_ARIMA, MODEL_BLEND])
        assert m["models"] == {} and "blend" in m["reason"]

    def test_sub_dollar_days_never_enter_the_match(self, tmp_path):
        t = _make_tracker(tmp_path)
        db = t._db_path
        self._naive(db, range(3))
        self._seed(db, MODEL_ARIMA, range(3), 0.05)
        ts = self._ts(10)
        for model, price in ((MODEL_NAIVE, 0.5), (MODEL_ARIMA, 0.9)):
            _raw_row(db, "AAA", model, 10, ts.isoformat(), price, actual=0.4,
                     day=eastern_trading_day(ts), origin=0.5)
        m = t.matched_skill_vs_naive(10, 365)
        assert m["n_common_days"] == 3
        assert m["models"][MODEL_ARIMA]["n"] == 3

    def test_empty_ledger_and_db_error_never_raise(self, tmp_path):
        t = _make_tracker(tmp_path)
        assert t.matched_skill_vs_naive(10, 365)["reason"] == "no completed forecasts in window"
        t._db_path = "/nonexistent/path/db.sqlite"
        t._conn = None
        assert t.matched_skill_vs_naive(10, 365)["reason"] == "error"


class TestPublishedValuesUnchangedByUnscorableRule:
    """2026-11 review: the unscorable rule is for REPORTING. The two reads
    that feed published values -- get_skill_weights (blend weights) and
    naive_gate_stats (F3 gate) -- must give exactly what they gave before the
    rule, also for a sub-$1 symbol."""

    def _ledger(self, tmp_path):
        t = _make_tracker(tmp_path)
        for i in range(6):
            ts = _days_ago(40 + 31 * i)
            t.record_forecasts("PENY", 30, {MODEL_ARIMA: 0.6 + 0.01 * i, MODEL_MONTE_CARLO_MEDIAN: 0.45,
                                            MODEL_NAIVE: 0.5}, ts)
        t.update_actuals("PENY", 30, 0.52, datetime.now(timezone.utc))
        return t

    def _strip_rule(self, db):
        """The same ledger as it would be without the rule: every matured row
        carries its squared error and no reason."""
        with _closing(_sqlite3.connect(db)) as conn, conn:
            conn.execute(
                "UPDATE forecast_errors SET squared_error = "
                "(actual_price - forecast_price) * (actual_price - forecast_price), "
                "unscorable_reason = NULL, origin_price = NULL WHERE actual_price IS NOT NULL")

    def test_get_skill_weights_pinned_for_a_sub_dollar_symbol(self, tmp_path):
        t = self._ledger(tmp_path)
        with _closing(_sqlite3.connect(t._db_path)) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM forecast_errors WHERE squared_error IS NOT NULL").fetchone()[0] == 0
        with_rule = t.get_skill_weights("PENY", 30, window_days=400, min_obs=2)
        assert set(with_rule) == {MODEL_ARIMA, MODEL_MONTE_CARLO_MEDIAN, MODEL_NAIVE}
        assert len(set(with_rule.values())) > 1  # warm path, not equal weights
        self._strip_rule(t._db_path)
        assert t.get_skill_weights("PENY", 30, window_days=400, min_obs=2) == with_rule

    def test_naive_gate_stats_pinned_for_a_sub_dollar_symbol(self, tmp_path):
        t = self._ledger(tmp_path)
        now = datetime.now(timezone.utc)
        with_rule = t.naive_gate_stats("PENY", [30], window_days=400, as_of=now, min_obs=1)
        self._strip_rule(t._db_path)
        assert t.naive_gate_stats("PENY", [30], window_days=400, as_of=now, min_obs=1) == with_rule


class TestOriginProxyAndScaleCheck:
    """2026-11 review: the stored-close stand-in is the close STRICTLY before
    the forecast day and at most ORIGIN_PROXY_MAX_AGE_DAYS old; backlog
    scoring (check_scale=True) leaves rows pending when an exact origin price
    and the stored bars disagree (a vendor re-adjustment) or the origin is
    unknown."""

    MADE = datetime(2026, 10, 1, 15, 0, tzinfo=timezone.utc)  # h=10 -> due 10-15
    AS_OF = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)

    def test_same_day_close_is_not_a_proxy_and_old_bars_are_too_old(self, tmp_path):
        from forecasting.forecast_tracker import ORIGIN_PROXY_MAX_AGE_DAYS, _prior_close

        closes = pd.Series([0.5, 2.0], index=pd.to_datetime(["2026-09-20", "2026-10-01"]))
        assert ORIGIN_PROXY_MAX_AGE_DAYS == 7
        assert _prior_close(closes, "2026-10-01") is None  # 09-20 is 11 days older
        assert _prior_close(closes, "2026-09-27") == 0.5   # 7 days: allowed
        assert _prior_close(closes, "2026-09-20") is None  # same day: never

    def test_split_readjusted_bars_leave_the_row_pending_as_scale_mismatch(self, tmp_path):
        """Forecast made at $80; the vendor later applied a 10:1 split to the
        whole stored history (so the forecast day reads ~$8): the row is left
        pending -- never scored against a rescaled close, never marked."""
        from forecasting.forecast_tracker import ORIGIN_BAR_SCALE_TOLERANCE

        assert ORIGIN_BAR_SCALE_TOLERANCE == 0.05
        t = _make_tracker(tmp_path)
        t.record_forecasts("SPLT", 10, {MODEL_ARIMA: 82.0, MODEL_NAIVE: 80.0}, self.MADE)
        rescaled = pd.DataFrame({"Close": [7.9, 8.0, 8.4]},
                                index=pd.to_datetime(["2026-09-30", "2026-10-01", "2026-10-15"]))
        plan = t.plan_actuals("SPLT", 10, self.AS_OF, bars=rescaled, check_scale=True)
        assert len(plan["scale_mismatch"]) == 2
        assert plan["score"] == {} and plan["unscorable"] == {}
        assert t.update_actuals("SPLT", 10, None, self.AS_OF, bars=rescaled, check_scale=True) == 0
        with _closing(_sqlite3.connect(t._db_path)) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM forecast_errors WHERE actual_price IS NULL "
                "AND unscorable_reason IS NULL").fetchone()[0] == 2
        # Unscaled bars agree (within 5%) -> scored normally.
        same = pd.DataFrame({"Close": [79.0, 80.5, 84.0]},
                            index=pd.to_datetime(["2026-09-30", "2026-10-01", "2026-10-15"]))
        assert t.update_actuals("SPLT", 10, None, self.AS_OF, bars=same, check_scale=True) == 2

    def test_unknown_origin_stays_pending_only_in_check_scale_mode(self, tmp_path):
        t = _make_tracker(tmp_path)
        t.record_forecasts("NOORG", 10, {MODEL_ARIMA: 50.0}, self.MADE)  # no naive
        bars = pd.DataFrame({"Close": [51.0]}, index=pd.to_datetime(["2026-10-15"]))  # no prior bar
        plan = t.plan_actuals("NOORG", 10, self.AS_OF, bars=bars, check_scale=True)
        assert len(plan["origin_unknown"]) == 1 and plan["score"] == {}
        # The live path keeps today's treatment for an unknown origin.
        assert t.update_actuals("NOORG", 10, None, self.AS_OF, bars=bars) == 1

    def test_write_detail_reports_planned_and_written_counts(self, tmp_path):
        t = _make_tracker(tmp_path)
        t.record_forecasts("OK", 10, {MODEL_ARIMA: 50.0, MODEL_NAIVE: 48.0}, self.MADE)
        bars = pd.DataFrame({"Close": [48.0, 52.0]}, index=pd.to_datetime(["2026-10-01", "2026-10-15"]))
        d = t.update_actuals_detail("OK", 10, None, self.AS_OF, bars=bars, check_scale=True)
        assert d["scored"] == d["planned_scored"] == 2 and d["error"] is None
        again = t.update_actuals_detail("OK", 10, None, self.AS_OF, bars=bars, check_scale=True)
        assert again["planned_scored"] == 0 and again["scored"] == 0


class TestPendingRowIndex:
    """Perf 2026-11-25 (.claude/perf_daemon_cycle_2026_11_notes.md): the
    partial pending-row index changes how plan_actuals finds a symbol's
    pending rows, never what it returns -- same plan, same dict/list order,
    and the same ledger after update_actuals -- while visiting far fewer rows."""

    AS_OF = datetime(2026, 11, 25, 20, 0, tzinfo=timezone.utc)
    MODELS = (MODEL_NAIVE, MODEL_HOLT_WINTERS, MODEL_ARIMA, MODEL_MONTE_CARLO, MODEL_BLEND)
    HORIZONS = (90, 10, 60, 30)

    def _build(self, db):
        """A ledger whose insert (id) order differs from the general index
        order: rows go in day-major with models and horizons scrambled, plus
        completed history and a second symbol, so (horizon, id) order and
        (model, horizon, ts, id) order disagree."""
        import random
        rng = random.Random(7)
        rows = []
        start = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)
        for d in range(120):
            ts = start + timedelta(days=d)
            for sym in ("AAPL", "MSFT"):
                for m in rng.sample(self.MODELS, len(self.MODELS)):
                    for h in rng.sample(self.HORIZONS, len(self.HORIZONS)):
                        price = 100.0 + rng.random() * 10
                        done = rng.random() < 0.6
                        origin = None if rng.random() < 0.3 else 100.0 + d * 0.1
                        rows.append((sym, m, h, ts.isoformat(), price,
                                     price + 1.0 if done else None,
                                     1.0 if done else None, ts.isoformat(),
                                     ts.date().isoformat(), origin))
        with _closing(_sqlite3.connect(db)) as conn, conn:
            conn.executemany(
                """INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts,
                       forecast_price, actual_price, squared_error, recorded_at, forecast_day,
                       origin_price) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )

    @staticmethod
    def _bars():
        idx = pd.bdate_range("2026-05-01", "2026-11-24")
        return pd.DataFrame({"Close": [100.0 + 0.1 * i for i in range(len(idx))]}, index=idx)

    @staticmethod
    def _drop_index(db):
        with _closing(_sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP INDEX IF EXISTS idx_fe_pending_symbol_horizon")

    def _two_ledgers(self, tmp_path):
        import shutil
        with_idx = os.path.join(str(tmp_path), "with_idx.db")
        ForecastTracker(db_path=with_idx)  # creates the table + every index
        self._build(with_idx)
        without_idx = os.path.join(str(tmp_path), "without_idx.db")
        shutil.copyfile(with_idx, without_idx)
        self._drop_index(without_idx)
        return with_idx, without_idx

    def test_index_is_created_and_used(self, tmp_path):
        with_idx, without_idx = self._two_ledgers(tmp_path)
        sql = ("EXPLAIN QUERY PLAN SELECT id FROM forecast_errors WHERE symbol = ? "
               "AND horizon_days IN (10, 30, 60, 90) AND forecast_ts <= ? AND actual_price IS NULL")
        with _closing(_sqlite3.connect(with_idx)) as conn:
            plan = " ".join(str(r) for r in conn.execute(sql, ("AAPL", self.AS_OF.isoformat())))
        assert "idx_fe_pending_symbol_horizon" in plan
        with _closing(_sqlite3.connect(without_idx)) as conn:
            plan = " ".join(str(r) for r in conn.execute(sql, ("AAPL", self.AS_OF.isoformat())))
        assert "idx_fe_pending_symbol_horizon" not in plan

    def test_plan_actuals_identical_including_order(self, tmp_path):
        with_idx, without_idx = self._two_ledgers(tmp_path)
        bars = self._bars()
        for sym in ("AAPL", "MSFT"):
            for check_scale in (False, True):
                a = ForecastTracker(db_path=with_idx, readonly=True).plan_actuals(
                    sym, list(self.HORIZONS), self.AS_OF, bars=bars, check_scale=check_scale)
                b = ForecastTracker(db_path=without_idx, readonly=True).plan_actuals(
                    sym, list(self.HORIZONS), self.AS_OF, bars=bars, check_scale=check_scale)
                assert a == b
                for key in a:
                    if isinstance(a[key], dict):
                        assert list(a[key]) == list(b[key]), key
                assert a["score"], "fixture must exercise scoring"

    def test_update_actuals_leaves_identical_ledger(self, tmp_path):
        with_idx, without_idx = self._two_ledgers(tmp_path)
        bars = self._bars()
        dumps = []
        for db in (with_idx, without_idx):
            t = ForecastTracker(db_path=db)
            n = sum(t.update_actuals(s, list(self.HORIZONS), None, self.AS_OF, bars=bars)
                    for s in ("AAPL", "MSFT"))
            assert n > 0
            with _closing(_sqlite3.connect(db)) as conn:
                dumps.append((n, conn.execute(
                    "SELECT * FROM forecast_errors ORDER BY id").fetchall()))
        assert dumps[0] == dumps[1]

    def test_pending_query_does_less_work(self, tmp_path):
        """Offline micro-benchmark as a call counter: SQLite VM instructions
        for the plan_actuals candidate query, with vs without the index."""
        with_idx, without_idx = self._two_ledgers(tmp_path)
        sql = ("SELECT id FROM forecast_errors WHERE symbol = ? AND horizon_days IN "
               "(10, 30, 60, 90) AND forecast_ts <= ? AND actual_price IS NULL")

        def steps(db):
            n = [0]
            with _closing(_sqlite3.connect(db)) as conn:
                conn.set_progress_handler(lambda: n.__setitem__(0, n[0] + 1) or 0, 100)
                rows = conn.execute(sql, ("AAPL", self.AS_OF.isoformat())).fetchall()
            return n[0], sorted(rows)

        fast, rows_fast = steps(with_idx)
        slow, rows_slow = steps(without_idx)
        assert rows_fast == rows_slow
        assert fast * 2 < slow, (fast, slow)


# ---------------------------------------------------------------------------
# record_forecasts' return value and batch()'s commit flag (C1 review fixes)
# ---------------------------------------------------------------------------

def _ledger_count(db: str) -> int:
    with _closing(_sqlite3.connect(db)) as conn:
        return conn.execute("SELECT COUNT(*) FROM forecast_errors").fetchone()[0]


def _fail_first_batch_commit(monkeypatch, tracker: ForecastTracker) -> list:
    """Make the first commit issued while a batch holds the lock raise."""
    real = tracker._timed_commit
    raised: list = []

    def flaky(conn):
        state = getattr(tracker._batch_local, "state", None)
        if state is not None and state.holding and not raised:
            raised.append(1)
            raise _sqlite3.OperationalError("database is locked")
        return real(conn)

    monkeypatch.setattr(tracker, "_timed_commit", flaky)
    return raised


class TestRecordForecastsReturn:
    def test_true_when_written(self, tmp_path):
        t = _make_tracker(tmp_path)
        assert t.record_forecasts("AAPL", 30, {"arima": 101.0}, datetime.now(timezone.utc)) is True
        assert _ledger_count(t._db_path) == 1

    def test_true_when_nothing_to_write(self, tmp_path):
        t = _make_tracker(tmp_path)
        assert t.record_forecasts("AAPL", 30, {"arima": 0.0}, datetime.now(timezone.utc)) is True
        assert _ledger_count(t._db_path) == 0

    def test_false_when_the_write_fails(self, tmp_path, monkeypatch):
        from decimal import Decimal
        # sqlite cannot bind a Decimal: the statement fails inside the write.
        # peewee (imported with yfinance by other tests in the same process)
        # registers a process-global sqlite3 Decimal adapter; drop it for this
        # test so the result never depends on test order.
        monkeypatch.delitem(_sqlite3.adapters, (Decimal, _sqlite3.PrepareProtocol), raising=False)
        t = _make_tracker(tmp_path)
        ok = t.record_forecasts("AAPL", 30, {"arima": Decimal("101")}, datetime.now(timezone.utc))
        assert ok is False
        assert _ledger_count(t._db_path) == 0

    def test_false_inside_a_batch_rolls_back_only_that_call(self, tmp_path, monkeypatch):
        from decimal import Decimal
        # No sqlite3 Decimal adapter (peewee's, test-order dependent): see above.
        monkeypatch.delitem(_sqlite3.adapters, (Decimal, _sqlite3.PrepareProtocol), raising=False)
        t = _make_tracker(tmp_path)
        now = datetime.now(timezone.utc)
        with t.batch():
            assert t.record_forecasts("AAA", 30, {"arima": 101.0}, now) is True
            assert t.record_forecasts("BBB", 30, {"naive": 100.0, "arima": Decimal("1")}, now) is False
            assert t.record_forecasts("CCC", 30, {"arima": 103.0}, now) is True
        assert t.last_batch_committed() is True
        with _closing(_sqlite3.connect(t._db_path)) as conn:
            syms = {r[0] for r in conn.execute("SELECT symbol FROM forecast_errors")}
        assert syms == {"AAA", "CCC"}


class TestBatchCommitFlag:
    def test_none_before_any_batch(self, tmp_path):
        assert _make_tracker(tmp_path).last_batch_committed() is None

    def test_true_after_a_committed_batch(self, tmp_path):
        t = _make_tracker(tmp_path)
        with t.batch():
            t.record_forecasts("AAPL", 30, {"arima": 101.0}, datetime.now(timezone.utc))
        assert t.last_batch_committed() is True
        assert _ledger_count(t._db_path) == 1

    def test_true_after_a_batch_with_no_writes(self, tmp_path):
        t = _make_tracker(tmp_path)
        with t.batch():
            pass
        assert t.last_batch_committed() is True

    def test_false_after_a_failed_final_commit_which_still_never_raises(self, tmp_path, monkeypatch):
        t = _make_tracker(tmp_path)
        raised = _fail_first_batch_commit(monkeypatch, t)
        with t.batch():  # must not raise (CONSTRAINT #6)
            t.record_forecasts("AAPL", 30, {"arima": 101.0}, datetime.now(timezone.utc))
        assert raised == [1]
        assert t.last_batch_committed() is False
        assert _ledger_count(t._db_path) == 0
        # The next batch starts fresh and reports its own outcome.
        with t.batch():
            t.record_forecasts("AAPL", 30, {"arima": 101.0}, datetime.now(timezone.utc))
        assert t.last_batch_committed() is True
        assert _ledger_count(t._db_path) == 1

    def test_false_after_a_block_that_raised(self, tmp_path):
        t = _make_tracker(tmp_path)
        with pytest.raises(RuntimeError):
            with t.batch():
                t.record_forecasts("AAPL", 30, {"arima": 101.0}, datetime.now(timezone.utc))
                raise RuntimeError("boom")
        assert t.last_batch_committed() is False
        assert _ledger_count(t._db_path) == 0

    def test_nested_block_reports_the_outer_outcome(self, tmp_path):
        t = _make_tracker(tmp_path)
        with t.batch():
            with t.batch():
                t.record_forecasts("AAPL", 30, {"arima": 101.0}, datetime.now(timezone.utc))
            assert t.last_batch_committed() is None  # the outer block has not ended
        assert t.last_batch_committed() is True

    def test_flag_is_per_thread(self, tmp_path):
        import threading
        t = _make_tracker(tmp_path)
        with t.batch():
            t.record_forecasts("AAPL", 30, {"arima": 101.0}, datetime.now(timezone.utc))
        seen = []
        th = threading.Thread(target=lambda: seen.append(t.last_batch_committed()))
        th.start()
        th.join()
        assert seen == [None]


class TestMonteCarloMedianIsTheBlendEligibleMcModel:
    """2026-12 forecast review: the published Monte Carlo point forecast is the
    GBM MEDIAN (``monte_carlo_median``); ``monte_carlo`` (the mean) is still
    recorded, with its band, but is measurement-only. The two names are never
    merged: years of mean rows sit under ``monte_carlo``."""

    @staticmethod
    def _gate_stats(n_eff, med, naive):
        return {"n": n_eff, "n_eff": n_eff, "median_abs_log_error": med,
                "naive_median_abs_log_error": naive}

    def test_set_membership(self):
        from forecasting.forecast_tracker import _SKILL_ARITHMETIC_EXCLUDED, RETIRED_MODEL_NAMES
        assert MODEL_MONTE_CARLO in NON_BLEND_MODEL_NAMES
        assert MODEL_MONTE_CARLO in _SKILL_ARITHMETIC_EXCLUDED
        assert MODEL_MONTE_CARLO_MEDIAN not in NON_BLEND_MODEL_NAMES
        assert MODEL_MONTE_CARLO_MEDIAN not in _SKILL_ARITHMETIC_EXCLUDED
        # Still recorded: not retired.
        assert MODEL_MONTE_CARLO not in RETIRED_MODEL_NAMES
        assert MODEL_MONTE_CARLO in ALL_MODEL_NAMES

    def test_naive_gate_admits_the_median_and_never_the_mean(self):
        from forecasting.forecast_tracker import compute_naive_gate
        stats = {
            MODEL_MONTE_CARLO: self._gate_stats(100, 0.01, 0.10),        # far better, but the mean
            MODEL_MONTE_CARLO_MEDIAN: self._gate_stats(100, 0.05, 0.10),
        }
        d = compute_naive_gate(stats, [MODEL_MONTE_CARLO, MODEL_MONTE_CARLO_MEDIAN], 0.005, 60)
        assert d["admitted"] == [MODEL_MONTE_CARLO_MEDIAN]
        assert d["weights"] == {MODEL_MONTE_CARLO_MEDIAN: pytest.approx(1.0)}
        assert MODEL_MONTE_CARLO not in d["weights"]
        assert MODEL_MONTE_CARLO not in d["rejected"]  # measurement-only: never a candidate
        # The mean alone can never avert the naive fallback.
        d2 = compute_naive_gate({MODEL_MONTE_CARLO: self._gate_stats(100, 0.01, 0.10)},
                                [MODEL_MONTE_CARLO], 0.005, 60)
        assert d2["fallback_to_naive"] is True and d2["weights"] == {}

    def test_skill_weights_weight_the_median_and_never_the_mean(self):
        w = compute_skill_weights_from_stats(
            {MODEL_ARIMA: (40, 4.0), MODEL_MONTE_CARLO_MEDIAN: (40, 1.0),
             MODEL_MONTE_CARLO: (40, 0.0001)}, 30,
        )
        assert MODEL_MONTE_CARLO not in w
        assert w[MODEL_MONTE_CARLO_MEDIAN] == pytest.approx(0.8)
        assert w[MODEL_ARIMA] == pytest.approx(0.2)
        # A mature mean alone cannot end the cold start.
        cold = compute_skill_weights_from_stats(
            {MODEL_ARIMA: (5, 4.0), MODEL_MONTE_CARLO_MEDIAN: (5, 1.0),
             MODEL_MONTE_CARLO: (400, 0.0001)}, 30,
        )
        assert cold == {MODEL_ARIMA: pytest.approx(0.5), MODEL_MONTE_CARLO_MEDIAN: pytest.approx(0.5)}
