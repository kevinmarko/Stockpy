"""
tests/test_pilots_observability.py
===================================
Unit tests for ``pilots/observability.py`` — the pure, dead-letter-safe reader
that assembles the Mission-Control composite for ``GET /observability/summary``:
portfolio risk metrics, the account equity curve + drawdown, the macro-regime
overlay, portfolio-wide forecast skill, and the risk-gate block log.

All network/engine dependencies are monkeypatched at their SOURCE module
(``data.historical_store.HistoricalStore``, ``forecasting.forecast_tracker
.ForecastTracker``) rather than on ``pilots.observability`` itself, since that
module does lazy (inside-function) imports — mirroring
``pilots/realized.py``'s test convention of patching ``data.robinhood_orders``
directly rather than the pilots-layer module.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest import mock

import pandas as pd
import pytest

from settings import settings
from pilots import observability as obs


@pytest.fixture(autouse=True)
def _reset_observability_summary_cache():
    """observability_summary caches its whole payload for 10 s; one test's
    payload must never answer another's."""
    obs.reset_observability_summary_cache()
    yield
    obs.reset_observability_summary_cache()


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _equity_df(values, start=datetime(2026, 1, 1, tzinfo=timezone.utc)):
    rows = []
    for i, v in enumerate(values):
        ts = start + timedelta(days=i)
        rows.append([_iso(ts), 500.0, float(v), 0.0])
    return pd.DataFrame(
        rows, columns=["fetched_at", "buying_power", "total_equity", "total_dividends"]
    )


# ---------------------------------------------------------------------------
# portfolio_risk_metrics
# ---------------------------------------------------------------------------


class TestPortfolioRiskMetrics:
    def test_cold_start_no_snapshots(self):
        class _Store:
            def account_snapshot_history(self, since=None):
                return pd.DataFrame()

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            out = obs.portfolio_risk_metrics()

        assert out["sharpe_ratio"] is None
        assert out["calmar_ratio"] is None
        assert out["max_drawdown"] is None
        assert out["max_drawdown_duration_days"] is None
        assert out["cagr"] is None
        assert out["n_snapshots"] == 0
        assert out["min_snapshots_required"] == 20
        assert out["reason"] and "No account snapshots" in out["reason"]

    def test_insufficient_snapshots_honest_reason(self):
        class _Store:
            def account_snapshot_history(self, since=None):
                return _equity_df([1000 + i for i in range(5)])

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            out = obs.portfolio_risk_metrics()

        assert out["n_snapshots"] == 5
        assert out["sharpe_ratio"] is None  # below MIN_SNAPSHOTS_FOR_STATS
        assert out["reason"] and "5 snapshot" in out["reason"]

    def test_warm_path_flat_growth_has_zero_drawdown(self):
        # A perfectly geometric series (constant per-day rate) has a
        # returns std of ~1e-16 -- floating-point noise, not a real signal --
        # which is exactly the degenerate case
        # calculate_equity_curve_metrics's Sharpe/Calmar guard (PR #501/#502)
        # is designed to catch and report as None. Vary the daily growth
        # rate (still always positive, so equity stays monotonically
        # increasing and max_drawdown stays exactly 0) to get a genuine,
        # above-noise-floor std for this "warm path" case.
        rates = [0.0005, 0.0015, 0.001, 0.002, 0.0008]
        values = [1000.0]
        for i in range(24):
            values.append(values[-1] * (1 + rates[i % len(rates)]))

        class _Store:
            def account_snapshot_history(self, since=None):
                return _equity_df(values)

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            out = obs.portfolio_risk_metrics()

        assert out["n_snapshots"] == 25
        assert out["reason"] is None
        assert out["sharpe_ratio"] is not None
        # Monotonically increasing equity never dips below its running peak.
        assert out["max_drawdown"] == pytest.approx(0.0, abs=1e-9)
        assert out["max_drawdown_duration_days"] == pytest.approx(0.0)
        assert out["cagr"] is not None

    def test_historical_store_construction_failure_degrades_to_empty(self):
        with mock.patch(
            "data.historical_store.HistoricalStore", side_effect=RuntimeError("db locked")
        ):
            out = obs.portfolio_risk_metrics()
        assert out["sharpe_ratio"] is None
        assert out["n_snapshots"] == 0
        assert out["reason"]


# ---------------------------------------------------------------------------
# portfolio_heat_metric
# ---------------------------------------------------------------------------


class _Pos:
    """Minimal stand-in for data.robinhood_portfolio.PortfolioPosition —
    portfolio_heat_metric only reads .unrealized_pl off each position."""

    def __init__(self, unrealized_pl):
        self.unrealized_pl = unrealized_pl


class _Snapshot:
    """Minimal stand-in for data.historical_store's reconstructed
    AccountSnapshot — portfolio_heat_metric only reads .positions,
    .total_equity, and .fetched_at."""

    def __init__(self, positions, total_equity, fetched_at=None):
        self.positions = positions
        self.total_equity = total_equity
        self.fetched_at = fetched_at


class TestPortfolioHeatMetric:
    def test_cold_start_no_snapshot(self):
        class _Store:
            def latest_account_snapshot(self):
                return None

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            out = obs.portfolio_heat_metric()

        assert out["heat_pct"] is None
        assert out["over_limit"] is None
        assert out["n_positions"] == 0
        assert out["max_portfolio_heat"] == pytest.approx(settings.MAX_PORTFOLIO_HEAT)
        assert out["reason"]

    def test_historical_store_construction_failure_degrades_to_empty(self):
        with mock.patch(
            "data.historical_store.HistoricalStore", side_effect=RuntimeError("db locked")
        ):
            out = obs.portfolio_heat_metric()
        assert out["heat_pct"] is None
        assert out["reason"]

    def test_missing_total_equity_is_honest_none_not_fabricated(self):
        snap = _Snapshot(positions={"AAPL": _Pos(-50.0)}, total_equity=None)

        class _Store:
            def latest_account_snapshot(self):
                return snap

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            out = obs.portfolio_heat_metric()

        assert out["heat_pct"] is None
        assert out["n_positions"] == 1
        assert "equity" in out["reason"].lower()

    def test_non_positive_total_equity_is_honest_none(self):
        snap = _Snapshot(positions={}, total_equity=0.0)

        class _Store:
            def latest_account_snapshot(self):
                return snap

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            out = obs.portfolio_heat_metric()

        assert out["heat_pct"] is None
        assert out["reason"]

    def test_all_profitable_positions_yield_zero_heat(self):
        snap = _Snapshot(
            positions={"AAPL": _Pos(120.0), "MSFT": _Pos(50.0)},
            total_equity=10_000.0,
        )

        class _Store:
            def latest_account_snapshot(self):
                return snap

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            out = obs.portfolio_heat_metric()

        assert out["heat_pct"] == pytest.approx(0.0)
        assert out["over_limit"] is False
        assert out["n_positions"] == 2
        assert out["reason"] is None

    def test_heat_matches_risk_gate_formula_exactly(self):
        # Mirrors execution/risk_gate.py::portfolio_heat_check's own formula:
        # sum(abs(unrealized_pl) for adverse positions) / account.equity.
        snap = _Snapshot(
            positions={
                "AAPL": _Pos(-300.0),   # adverse
                "MSFT": _Pos(-200.0),   # adverse
                "NVDA": _Pos(400.0),    # profitable — excluded from the numerator
            },
            total_equity=10_000.0,
        )

        class _Store:
            def latest_account_snapshot(self):
                return snap

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            out = obs.portfolio_heat_metric()

        assert out["heat_pct"] == pytest.approx((300.0 + 200.0) / 10_000.0)
        assert out["n_positions"] == 3
        assert out["reason"] is None

    def test_over_limit_flag_true_when_heat_exceeds_configured_ceiling(self):
        snap = _Snapshot(
            positions={"TSLA": _Pos(-900.0)},
            total_equity=10_000.0,  # 9% heat
        )

        class _Store:
            def latest_account_snapshot(self):
                return snap

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            with mock.patch.object(settings, "MAX_PORTFOLIO_HEAT", 0.06):
                out = obs.portfolio_heat_metric()

        assert out["heat_pct"] == pytest.approx(0.09)
        assert out["max_portfolio_heat"] == pytest.approx(0.06)
        assert out["over_limit"] is True

    def test_non_finite_unrealized_pl_is_skipped_not_fatal(self):
        snap = _Snapshot(
            positions={"AAPL": _Pos(float("nan")), "MSFT": _Pos(-100.0)},
            total_equity=1_000.0,
        )

        class _Store:
            def latest_account_snapshot(self):
                return snap

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            out = obs.portfolio_heat_metric()

        assert out["heat_pct"] == pytest.approx(0.1)  # only the -100.0 counts
        assert out["reason"] is None

    def test_as_of_reflects_snapshot_fetched_at(self):
        ts = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)
        snap = _Snapshot(positions={}, total_equity=5_000.0, fetched_at=ts)

        class _Store:
            def latest_account_snapshot(self):
                return snap

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            out = obs.portfolio_heat_metric()

        assert out["as_of"] == ts.isoformat()


# ---------------------------------------------------------------------------
# equity_curve_with_drawdown
# ---------------------------------------------------------------------------


class TestEquityCurveWithDrawdown:
    def test_cold_start_empty_points(self):
        class _Store:
            def account_snapshot_history(self, since=None):
                return pd.DataFrame()

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            out = obs.equity_curve_with_drawdown("1Y")

        assert out["range"] == "1Y"
        assert out["points"] == []
        assert out["reason"]

    def test_drawdown_computed_against_running_peak(self):
        values = [100, 110, 105, 120, 90, 95]

        class _Store:
            def account_snapshot_history(self, since=None):
                return _equity_df(values)

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            out = obs.equity_curve_with_drawdown("2Y")  # wide range: no truncation

        points = out["points"]
        assert len(points) == 6
        assert [p["equity"] for p in points] == [100.0, 110.0, 105.0, 120.0, 90.0, 95.0]
        expected_dd = [0.0, 0.0, (105 - 110) / 110, 0.0, (90 - 120) / 120, (95 - 120) / 120]
        for p, exp in zip(points, expected_dd):
            assert p["drawdown"] == pytest.approx(exp, abs=1e-9)
        assert out["reason"] is None

    def test_range_zoom_truncates_older_points(self):
        values = list(range(100, 130))  # 30 daily points

        class _Store:
            def account_snapshot_history(self, since=None):
                return _equity_df(values)

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            full = obs.equity_curve_with_drawdown("2Y")
            zoomed = obs.equity_curve_with_drawdown("1W")

        assert len(zoomed["points"]) < len(full["points"])
        assert len(zoomed["points"]) >= 2

    def test_dedupes_same_day_snapshots_to_last(self):
        ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = [
            [_iso(ts), 500.0, 100.0, 0.0],
            [_iso(ts + timedelta(hours=6)), 500.0, 105.0, 0.0],  # same calendar day
            [_iso(ts + timedelta(days=1)), 500.0, 110.0, 0.0],
        ]
        df = pd.DataFrame(
            rows, columns=["fetched_at", "buying_power", "total_equity", "total_dividends"]
        )

        class _Store:
            def account_snapshot_history(self, since=None):
                return df

        with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
            out = obs.equity_curve_with_drawdown("2Y")

        assert len(out["points"]) == 2  # 2 distinct calendar days
        assert out["points"][0]["equity"] == 105.0  # last snapshot of day 1, not the first

    def test_unreadable_store_degrades_to_empty(self):
        with mock.patch(
            "data.historical_store.HistoricalStore", side_effect=RuntimeError("db locked")
        ):
            out = obs.equity_curve_with_drawdown("1Y")
        assert out["points"] == []
        assert out["reason"]


# ---------------------------------------------------------------------------
# regime_overlay
# ---------------------------------------------------------------------------


class TestRegimeOverlay:
    def test_none_snapshot_is_honest_empty(self):
        out = obs.regime_overlay(None)
        assert out["market_regime"] is None
        assert out["sahm_rule"] is None
        assert out["macro_kill_switch"] is None
        assert out["reason"]

    def test_full_snapshot_maps_every_field(self):
        snap = {
            "timestamp": "2026-07-11T21:05:00+00:00",
            "market_regime": "RISK ON",
            "vix": 14.8,
            "yield_curve": 0.42,
            "sahm_rule": 0.13,
            "high_yield_oas": 3.21,
            "hmm_risk_on_probability": 0.78,
            "kill_switch_active": False,
            "macro_regime_gate_enabled": True,
            "macro_kill_switch": False,
        }
        out = obs.regime_overlay(snap)
        assert out["as_of"] == "2026-07-11T21:05:00+00:00"
        assert out["market_regime"] == "RISK ON"
        assert out["vix"] == pytest.approx(14.8)
        assert out["sahm_rule"] == pytest.approx(0.13)
        assert out["high_yield_oas"] == pytest.approx(3.21)
        assert out["yield_curve"] == pytest.approx(0.42)
        assert out["hmm_risk_on_probability"] == pytest.approx(0.78)
        assert out["kill_switch_active"] is False
        assert out["macro_regime_gate_enabled"] is True
        assert out["macro_kill_switch"] is False
        assert out["reason"] is None

    def test_missing_hmm_field_is_null_not_fabricated(self):
        snap = {"timestamp": "t", "market_regime": "NEUTRAL"}
        out = obs.regime_overlay(snap)
        assert out["hmm_risk_on_probability"] is None
        assert out["sahm_rule"] is None
        assert out["reason"] is None  # a real (if sparse) snapshot, not cold start

    def test_empty_dict_snapshot_is_treated_as_cold_start(self):
        out = obs.regime_overlay({})
        assert out["reason"]

    def test_macro_kill_switch_passes_through_true(self):
        """A pure passthrough of the snapshot's already-computed verdict —
        regime_overlay never re-derives it from raw thresholds itself."""
        snap = {"timestamp": "t", "market_regime": "RECESSION", "macro_kill_switch": True}
        out = obs.regime_overlay(snap)
        assert out["macro_kill_switch"] is True

    def test_macro_kill_switch_missing_from_snapshot_is_null_not_false(self):
        """A snapshot written before this field existed (or with no macro DTO
        that cycle) must degrade to None, never a fabricated False that would
        read as 'confirmed not tripped' (CONSTRAINT #4)."""
        snap = {"timestamp": "t", "market_regime": "NEUTRAL"}
        out = obs.regime_overlay(snap)
        assert "macro_kill_switch" in out
        assert out["macro_kill_switch"] is None

    def test_empty_regime_macro_kill_switch_is_null(self):
        """_empty_regime's all-None shape includes macro_kill_switch."""
        out = obs._empty_regime("cold start")
        assert out["macro_kill_switch"] is None


# ---------------------------------------------------------------------------
# portfolio_forecast_skill
# ---------------------------------------------------------------------------


# Since 2026-11-19 skill maturity counts NON-overlapping h-day outcomes, so
# rows meant as independent observations are spaced one 30-business-day
# horizon apart (46 calendar days always holds >= 30 weekdays), and the
# window is wide enough to hold them all.
_H30_SPACING = 46
_WIDE_WINDOW = 2000


def _make_forecast_db(path, rows):
    """Create a ``forecast_errors`` table at ``path`` with the given rows.

    ``rows``: list of (symbol, model_name, horizon_days, forecast_ts_iso,
    forecast_price, actual_price, squared_error, recorded_at_iso).
    """
    conn = sqlite3.connect(str(path))
    conn.execute(
        """CREATE TABLE forecast_errors (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol         TEXT    NOT NULL,
            model_name     TEXT    NOT NULL,
            horizon_days   INTEGER NOT NULL,
            forecast_ts    TEXT    NOT NULL,
            forecast_price REAL    NOT NULL,
            actual_price   REAL,
            squared_error  REAL,
            recorded_at    TEXT    NOT NULL
        )"""
    )
    conn.executemany(
        """INSERT INTO forecast_errors
           (symbol, model_name, horizon_days, forecast_ts, forecast_price,
            actual_price, squared_error, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        rows,
    )
    conn.commit()
    conn.close()


def _make_forecast_db_with_bounds(path, rows):
    """Like ``_make_forecast_db`` but also populates ``forecast_lower``/
    ``forecast_upper`` — the two columns ``_forecast_coverage_stats_by_symbol``
    reads.

    ``rows``: list of (symbol, model_name, horizon_days, forecast_ts_iso,
    forecast_price, actual_price, squared_error, forecast_lower,
    forecast_upper, recorded_at_iso).
    """
    conn = sqlite3.connect(str(path))
    conn.execute(
        """CREATE TABLE forecast_errors (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol         TEXT    NOT NULL,
            model_name     TEXT    NOT NULL,
            horizon_days   INTEGER NOT NULL,
            forecast_ts    TEXT    NOT NULL,
            forecast_price REAL    NOT NULL,
            actual_price   REAL,
            squared_error  REAL,
            forecast_lower REAL,
            forecast_upper REAL,
            recorded_at    TEXT    NOT NULL
        )"""
    )
    conn.executemany(
        """INSERT INTO forecast_errors
           (symbol, model_name, horizon_days, forecast_ts, forecast_price,
            actual_price, squared_error, forecast_lower, forecast_upper, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        rows,
    )
    conn.commit()
    conn.close()


def _tracker_factory_for(db_path):
    """Build a ``ForecastTracker`` factory bound to a fixed db_path — patched
    onto ``forecasting.forecast_tracker.ForecastTracker`` so
    ``pilots.observability``'s lazy ``from forecasting.forecast_tracker import
    ForecastTracker`` picks up a real tracker pointed at the test's tmp DB."""
    from forecasting.forecast_tracker import ForecastTracker as _Real

    def _factory(*args, **kwargs):
        kwargs["db_path"] = str(db_path)
        return _Real(*args, **kwargs)

    return _factory


class TestPortfolioForecastSkill:
    def test_no_history_is_honest_empty(self):
        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=RuntimeError("unavailable"),
        ):
            out = obs.portfolio_forecast_skill(horizon_days=30)

        assert out["reliability_curve"] == []
        assert out["skill_weights"] == {}
        assert out["pending"] == 0
        assert out["completed"] == 0
        assert out["reason"]

    def test_warm_path_single_model_gets_full_weight(self, tmp_path):
        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        rows = []
        for sym in ("AAPL", "MSFT", "NVDA"):
            for j in range(12):
                ts = _iso(now - timedelta(days=5 + _H30_SPACING * j))
                forecast_price = 100.0
                actual_price = 101.0 + (j % 3)
                sq_err = (actual_price - forecast_price) ** 2
                rows.append((sym, "arima", 30, ts, forecast_price, actual_price, sq_err, ts))
        _make_forecast_db(db_path, rows)

        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=_tracker_factory_for(db_path),
        ):
            out = obs.portfolio_forecast_skill(horizon_days=30, window_days=_WIDE_WINDOW, min_obs=10)

        assert out["completed"] == 36  # 3 symbols * 12 rows
        assert out["pending"] == 0
        assert out["reason"] is None
        assert out["skill_weights"] == {"arima": pytest.approx(1.0)}

    def test_graduated_degrade_excludes_immature_model(self, tmp_path):
        """One mature model + one immature model (below min_obs) -> the
        graduated-degrade convention (CLAUDE.md) excludes the immature model
        and gives the mature model its full weight, instead of collapsing
        the whole blend to a uniform 50/50 split across both."""
        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        rows = []
        # arima: plenty of history -> mature.
        for j in range(20):
            ts = _iso(now - timedelta(days=5 + _H30_SPACING * j))
            rows.append(("AAPL", "arima", 30, ts, 100.0, 101.0, 1.0, ts))
        # monte_carlo: too few rows to be confident -> immature, excluded.
        for j in range(3):
            ts = _iso(now - timedelta(days=5 + _H30_SPACING * j))
            rows.append(("AAPL", "monte_carlo", 30, ts, 100.0, 102.0, 4.0, ts))
        _make_forecast_db(db_path, rows)

        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=_tracker_factory_for(db_path),
        ):
            out = obs.portfolio_forecast_skill(horizon_days=30, window_days=_WIDE_WINDOW, min_obs=10)

        assert out["skill_weights"] == {"arima": pytest.approx(1.0)}
        assert out["n_by_model"] == {"arima": 20, "monte_carlo": 3}

    def test_pending_rows_counted_separately_from_completed(self, tmp_path):
        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        ts = _iso(now)
        rows = [
            ("AAPL", "arima", 30, ts, 100.0, None, None, ts),
            ("MSFT", "arima", 30, ts, 100.0, None, None, ts),
        ]
        _make_forecast_db(db_path, rows)

        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=_tracker_factory_for(db_path),
        ):
            out = obs.portfolio_forecast_skill(horizon_days=30)

        assert out["pending"] == 2
        assert out["completed"] == 0
        assert out["skill_weights"] == {}


def _snapshot_with_symbols(symbols):
    return {"signals": [{"symbol": s} for s in symbols]}


class TestForecastSkillBySymbol:
    """forecast_skill_by_symbol_summary — the per-symbol x per-horizon
    breakdown (rank 7 of the Mission Control research backlog). Same
    cold-start/inverse-RMSE formula as TestPortfolioForecastSkill above,
    just grouped one dimension further; these tests focus on the things that
    ARE different: symbol extraction/dedup/cap, per-symbol independence, and
    the "never omit a requested symbol" contract."""

    def test_empty_snapshot_is_honest_empty(self):
        out = obs.forecast_skill_by_symbol_summary(snapshot=None, horizon_days=30)
        assert out["rows"] == []
        assert out["reason"]

    def test_tracker_unavailable_is_honest_empty(self):
        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=RuntimeError("unavailable"),
        ):
            out = obs.forecast_skill_by_symbol_summary(
                snapshot=_snapshot_with_symbols(["AAPL"]), horizon_days=30
            )
        assert out["rows"] == []
        assert out["reason"]

    def test_warm_path_computes_independent_weights_per_symbol(self, tmp_path):
        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        rows = []
        # AAPL: arima alone -> full weight 1.0.
        for j in range(12):
            ts = _iso(now - timedelta(days=5 + _H30_SPACING * j))
            rows.append(("AAPL", "arima", 30, ts, 100.0, 101.0, 1.0, ts))
        # MSFT: arima clearly beats monte_carlo (lower MSE) -> arima gets the
        # larger inverse-RMSE share, not an even split with AAPL's numbers.
        for j in range(12):
            ts = _iso(now - timedelta(days=5 + _H30_SPACING * j))
            rows.append(("MSFT", "arima", 30, ts, 100.0, 100.5, 0.25, ts))
            rows.append(("MSFT", "monte_carlo_median", 30, ts, 100.0, 104.0, 16.0, ts))  # blend-eligible MC model since 2026-12
        _make_forecast_db(db_path, rows)

        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=_tracker_factory_for(db_path),
        ):
            out = obs.forecast_skill_by_symbol_summary(
                snapshot=_snapshot_with_symbols(["AAPL", "MSFT", "NVDA"]),
                horizon_days=30,
                window_days=_WIDE_WINDOW,
                min_obs=10,
            )

        assert out["reason"] is None
        by_symbol = {r["symbol"]: r for r in out["rows"]}
        # Every requested symbol is present -- NVDA has zero DB rows but is
        # never silently dropped from the table.
        assert set(by_symbol) == {"AAPL", "MSFT", "NVDA"}

        assert by_symbol["AAPL"]["completed"] == 12
        assert by_symbol["AAPL"]["skill_weights"] == {"arima": pytest.approx(1.0)}

        assert by_symbol["MSFT"]["completed"] == 24
        assert by_symbol["MSFT"]["skill_weights"]["arima"] > by_symbol["MSFT"]["skill_weights"]["monte_carlo_median"]
        assert sum(by_symbol["MSFT"]["skill_weights"].values()) == pytest.approx(1.0)

        assert by_symbol["NVDA"] == {
            "symbol": "NVDA",
            "pending": 0,
            "completed": 0,
            "skill_weights": {},
            "n_by_model": {},
            "decay_pct": None,
            "decay_reason": mock.ANY,
            "mc_coverage_n": 0,
            "mc_coverage_pct": None,
            "mc_nominal_coverage_pct": pytest.approx(90.0),
            "mc_interval_score": None,
            "mc_coverage_reason": mock.ANY,
        }

    def test_graduated_degrade_excludes_immature_model_per_symbol(self, tmp_path):
        """Same graduated-degrade convention as
        TestPortfolioForecastSkill.test_graduated_degrade_excludes_immature_model,
        one dimension further (per-symbol)."""
        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        rows = []
        for j in range(20):
            ts = _iso(now - timedelta(days=5 + _H30_SPACING * j))
            rows.append(("AAPL", "arima", 30, ts, 100.0, 101.0, 1.0, ts))
        for j in range(3):  # too few rows to clear min_obs
            ts = _iso(now - timedelta(days=5 + _H30_SPACING * j))
            rows.append(("AAPL", "monte_carlo", 30, ts, 100.0, 102.0, 4.0, ts))
        _make_forecast_db(db_path, rows)

        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=_tracker_factory_for(db_path),
        ):
            out = obs.forecast_skill_by_symbol_summary(
                snapshot=_snapshot_with_symbols(["AAPL"]),
                horizon_days=30,
                window_days=_WIDE_WINDOW,
                min_obs=10,
            )

        row = out["rows"][0]
        assert row["skill_weights"] == {"arima": pytest.approx(1.0)}
        assert row["n_by_model"] == {"arima": 20, "monte_carlo": 3}

    def test_pending_counted_separately_and_per_symbol(self, tmp_path):
        db_path = tmp_path / "forecasts.db"
        ts = _iso(datetime.now(timezone.utc))
        rows = [
            ("AAPL", "arima", 30, ts, 100.0, None, None, ts),
            ("AAPL", "arima", 30, ts, 100.0, None, None, ts),
            ("MSFT", "arima", 30, ts, 100.0, None, None, ts),
        ]
        _make_forecast_db(db_path, rows)

        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=_tracker_factory_for(db_path),
        ):
            out = obs.forecast_skill_by_symbol_summary(
                snapshot=_snapshot_with_symbols(["AAPL", "MSFT"]), horizon_days=30
            )

        by_symbol = {r["symbol"]: r for r in out["rows"]}
        assert by_symbol["AAPL"]["pending"] == 2
        assert by_symbol["MSFT"]["pending"] == 1
        assert by_symbol["AAPL"]["completed"] == 0

    def test_symbols_are_deduped_and_capped_at_30(self, tmp_path):
        db_path = tmp_path / "forecasts.db"
        _make_forecast_db(db_path, [])
        symbols = [f"SYM{i}" for i in range(35)] + ["SYM0"]  # 35 unique + 1 dup

        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=_tracker_factory_for(db_path),
        ):
            out = obs.forecast_skill_by_symbol_summary(
                snapshot=_snapshot_with_symbols(symbols), horizon_days=30
            )

        # No history at all -> honest empty, but the cap/dedup applies before
        # that check runs; assert indirectly via a warm-path variant instead
        # so we can actually observe which symbols were queried.
        assert out["rows"] == []
        assert out["reason"]

    def test_symbol_cap_is_exactly_thirty_on_the_warm_path(self, tmp_path):
        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        symbols = [f"SYM{i}" for i in range(35)]
        rows = []
        for sym in symbols:  # give every symbol (including the 31st+) real history
            for j in range(12):
                ts = _iso(now - timedelta(days=5 + _H30_SPACING * j))
                rows.append((sym, "arima", 30, ts, 100.0, 101.0, 1.0, ts))
        _make_forecast_db(db_path, rows)

        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=_tracker_factory_for(db_path),
        ):
            out = obs.forecast_skill_by_symbol_summary(
                snapshot=_snapshot_with_symbols(symbols), horizon_days=30, window_days=_WIDE_WINDOW, min_obs=10
            )

        assert len(out["rows"]) == 30
        assert {r["symbol"] for r in out["rows"]} == set(symbols[:30])

    def test_mc_coverage_keys_present_with_known_fraction(self, tmp_path):
        """The 5 new mc_* keys land in each row with the correct values,
        computed via the SAME (actual_price, forecast_lower, forecast_upper)
        rows compute_coverage_and_interval_score would score directly."""
        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        rows = []
        # AAPL/monte_carlo: 6 covered + 2 missed (out of the published
        # interval) -> a known 75% empirical coverage.
        for j in range(6):
            ts = _iso(now - timedelta(days=10 + j))
            rows.append(("AAPL", "monte_carlo", 30, ts, 100.0, 100.0, 0.0, 90.0, 110.0, ts))
        for j in range(2):
            ts = _iso(now - timedelta(days=20 + j))
            rows.append(("AAPL", "monte_carlo", 30, ts, 100.0, 100.0, 0.0, 95.0, 99.0, ts))
        _make_forecast_db_with_bounds(db_path, rows)

        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=_tracker_factory_for(db_path),
        ):
            out = obs.forecast_skill_by_symbol_summary(
                snapshot=_snapshot_with_symbols(["AAPL"]), horizon_days=30, window_days=90
            )

        row = out["rows"][0]
        assert row["mc_coverage_n"] == 8
        assert row["mc_coverage_pct"] == pytest.approx(75.0)
        assert row["mc_nominal_coverage_pct"] == pytest.approx(90.0)
        assert row["mc_interval_score"] == pytest.approx(21.0)
        assert row["mc_coverage_reason"] is None

    def test_mc_coverage_cold_start_degrades_honestly(self, tmp_path):
        """A symbol with no bounded forecast history yet gets the same honest
        degrade as the existing decay_pct cold-start case -- never a
        fabricated coverage/interval-score number (CONSTRAINT #4)."""
        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        # AAPL has ordinary (unbounded) arima history so the symbol clears
        # the "any_history" bar and its row is actually returned, but zero
        # monte_carlo rows with published bounds.
        rows = []
        for j in range(12):
            ts = _iso(now - timedelta(days=5 + j))
            rows.append(("AAPL", "arima", 30, ts, 100.0, 101.0, 1.0, ts))
        _make_forecast_db(db_path, rows)

        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=_tracker_factory_for(db_path),
        ):
            out = obs.forecast_skill_by_symbol_summary(
                snapshot=_snapshot_with_symbols(["AAPL"]), horizon_days=30, window_days=90, min_obs=10
            )

        row = out["rows"][0]
        assert row["mc_coverage_n"] == 0
        assert row["mc_coverage_pct"] is None
        assert row["mc_interval_score"] is None
        assert row["mc_nominal_coverage_pct"] == pytest.approx(90.0)
        assert row["mc_coverage_reason"]

    def test_mc_coverage_via_real_forecast_tracker_record_and_update(self, tmp_path):
        """End-to-end through the REAL ForecastTracker.record_forecasts(...,
        model_bounds=...) + update_actuals(...) API (not a hand-built sqlite
        fixture) -- proves the wiring works against genuinely-written rows,
        not just a hand-shaped table."""
        from forecasting.forecast_tracker import ForecastTracker

        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        tracker = ForecastTracker(db_path=str(db_path))

        # 6 rows whose published interval contains the eventual actual price
        # (covered), 2 whose interval does not (missed) -- comfortably past
        # the 30-day horizon relative to `now` so update_actuals treats every
        # row as due. 30 horizon_days is BUSINESS days (~42 calendar days),
        # so offsets need real margin past that, not just "> 30 days".
        for j in range(6):
            ts = now - timedelta(days=55 + j)
            tracker.record_forecasts(
                "ZZTEST", 30, {"monte_carlo": 100.0}, forecast_ts=ts,
                model_bounds={"monte_carlo": (90.0, 110.0)},
            )
        for j in range(2):
            ts = now - timedelta(days=65 + j)
            tracker.record_forecasts(
                "ZZTEST", 30, {"monte_carlo": 100.0}, forecast_ts=ts,
                model_bounds={"monte_carlo": (95.0, 99.0)},
            )

        # Force the fallback-price path (deterministic actual_price for every
        # row) rather than a real HistoricalStore due-date-close lookup,
        # which would depend on real market data this unit test must not
        # touch.
        with mock.patch.object(settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", False):
            updated = tracker.update_actuals("ZZTEST", 30, actual_price=100.0, as_of=now)
        assert updated == 8

        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=_tracker_factory_for(db_path),
        ):
            out = obs.forecast_skill_by_symbol_summary(
                snapshot=_snapshot_with_symbols(["ZZTEST"]), horizon_days=30, window_days=90
            )

        row = out["rows"][0]
        assert row["mc_coverage_n"] == 8
        assert row["mc_coverage_pct"] == pytest.approx(75.0)
        assert row["mc_interval_score"] == pytest.approx(21.0)
        assert row["mc_coverage_reason"] is None


# ---------------------------------------------------------------------------
# _forecast_coverage_stats_by_symbol (direct)
# ---------------------------------------------------------------------------


class TestForecastCoverageStatsBySymbol:
    """Direct tests of ``_forecast_coverage_stats_by_symbol`` -- the bulk-SQL
    sibling of ``ForecastTracker.coverage_report``/``interval_score_stats``."""

    def test_known_coverage_fraction(self, tmp_path):
        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        rows = []
        for j in range(6):
            ts = _iso(now - timedelta(days=10 + j))
            rows.append(("AAPL", "monte_carlo", 30, ts, 100.0, 100.0, 0.0, 90.0, 110.0, ts))
        for j in range(2):
            ts = _iso(now - timedelta(days=20 + j))
            rows.append(("AAPL", "monte_carlo", 30, ts, 100.0, 100.0, 0.0, 95.0, 99.0, ts))
        _make_forecast_db_with_bounds(db_path, rows)

        result = obs._forecast_coverage_stats_by_symbol(str(db_path), ["AAPL"], 30, 90)

        assert result["AAPL"]["n"] == 8
        assert result["AAPL"]["coverage_pct"] == pytest.approx(75.0)
        assert result["AAPL"]["interval_score"] == pytest.approx(21.0)
        assert result["AAPL"]["reason"] is None

    def test_below_min_obs_is_honest_none(self, tmp_path):
        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        rows = []
        for j in range(3):  # below _MC_COVERAGE_MIN_OBS (5)
            ts = _iso(now - timedelta(days=10 + j))
            rows.append(("MSFT", "monte_carlo", 30, ts, 100.0, 100.0, 0.0, 90.0, 110.0, ts))
        _make_forecast_db_with_bounds(db_path, rows)

        result = obs._forecast_coverage_stats_by_symbol(str(db_path), ["MSFT"], 30, 90)

        assert result["MSFT"]["n"] == 3
        assert result["MSFT"]["coverage_pct"] is None
        assert result["MSFT"]["interval_score"] is None
        assert "insufficient_history" in result["MSFT"]["reason"]
        assert "n=3" in result["MSFT"]["reason"]
        assert "min_obs=5" in result["MSFT"]["reason"]

    def test_symbol_with_zero_rows_still_present(self, tmp_path):
        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        rows = [
            ("AAPL", "monte_carlo", 30, _iso(now - timedelta(days=j)), 100.0, 100.0, 0.0, 90.0, 110.0, _iso(now))
            for j in range(6)
        ]
        _make_forecast_db_with_bounds(db_path, rows)

        result = obs._forecast_coverage_stats_by_symbol(str(db_path), ["AAPL", "GOOG"], 30, 90)

        assert set(result) == {"AAPL", "GOOG"}
        assert result["GOOG"] == {
            "n": 0,
            "coverage_pct": None,
            "interval_score": None,
            "reason": "insufficient_history (n=0 < min_obs=5)",
        }

    def test_empty_symbols_list_returns_empty_dict(self, tmp_path):
        db_path = tmp_path / "forecasts.db"
        _make_forecast_db_with_bounds(db_path, [])
        assert obs._forecast_coverage_stats_by_symbol(str(db_path), [], 30, 90) == {}

    def test_rows_missing_bounds_or_actual_are_excluded(self, tmp_path):
        """A row with no published interval (point-forecast model) or no
        actualized price yet must never count toward n / coverage -- these
        are structurally different from "the interval missed" (CONSTRAINT #4)."""
        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        rows = []
        # 5 fully-qualified monte_carlo rows -> exactly clears min_obs.
        for j in range(5):
            ts = _iso(now - timedelta(days=10 + j))
            rows.append(("AAPL", "monte_carlo", 30, ts, 100.0, 100.0, 0.0, 90.0, 110.0, ts))
        # A point-forecast model with no bounds at all -- must be excluded.
        for j in range(5):
            ts = _iso(now - timedelta(days=10 + j))
            rows.append(("AAPL", "arima", 30, ts, 100.0, 100.0, 0.0, None, None, ts))
        # A pending (not yet actualized) monte_carlo row -- must be excluded.
        ts = _iso(now - timedelta(days=1))
        rows.append(("AAPL", "monte_carlo", 30, ts, 100.0, None, None, 90.0, 110.0, ts))
        _make_forecast_db_with_bounds(db_path, rows)

        result = obs._forecast_coverage_stats_by_symbol(str(db_path), ["AAPL"], 30, 90)

        assert result["AAPL"]["n"] == 5
        assert result["AAPL"]["coverage_pct"] == pytest.approx(100.0)
        assert result["AAPL"]["reason"] is None


# ---------------------------------------------------------------------------
# risk_gate_block_log
# ---------------------------------------------------------------------------


class TestRiskGateBlockLog:
    def test_missing_file_is_honest_empty(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            out = obs.risk_gate_block_log()
        assert out["entries"] == []
        assert out["count"] == 0
        assert out["reason"]

    def test_reads_jsonl_newest_first_and_skips_malformed(self, tmp_path):
        log_path = tmp_path / "risk_gate_blocks.jsonl"
        lines = [
            json.dumps({"symbol": "AAPL", "check": "max_position_size", "ts": "2026-07-01"}),
            "{not valid json",
            json.dumps({"symbol": "MSFT", "check": "daily_loss_limit", "ts": "2026-07-02"}),
        ]
        log_path.write_text("\n".join(lines), encoding="utf-8")

        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            out = obs.risk_gate_block_log()

        assert out["count"] == 2  # malformed line skipped
        assert out["entries"][0]["symbol"] == "MSFT"  # newest first
        assert out["entries"][1]["symbol"] == "AAPL"
        assert out["reason"] is None

    def test_respects_n_limit(self, tmp_path):
        log_path = tmp_path / "risk_gate_blocks.jsonl"
        lines = [json.dumps({"i": i}) for i in range(10)]
        log_path.write_text("\n".join(lines), encoding="utf-8")

        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            out = obs.risk_gate_block_log(n=3)

        assert out["count"] == 3
        assert [e["i"] for e in out["entries"]] == [9, 8, 7]


# ---------------------------------------------------------------------------
# circuit_breaker_summary — merged kill-switch + risk-gate-block severity view
# (calls shared.circuit_breakers directly; see that module's own
# tests/test_circuit_breakers.py for the underlying derivation logic).
# ---------------------------------------------------------------------------


class TestCircuitBreakerSummary:
    def test_cold_start_is_honest_empty(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            out = obs.circuit_breaker_summary()
        assert out["trips"] == []
        assert out["counts"] == {"critical": 0, "warning": 0, "total": 0}
        assert out["window_hours"] == 24
        assert out["reason"]

    def test_kill_switch_active_surfaces_as_critical_trip_first(self, tmp_path):
        (tmp_path / "KILL_SWITCH").write_text("Manual halt from operator", encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            out = obs.circuit_breaker_summary()
        assert out["counts"] == {"critical": 1, "warning": 0, "total": 1}
        assert out["trips"][0]["name"] == "global_kill_switch"
        assert out["trips"][0]["severity"] == "CRITICAL"
        assert "Manual halt" in out["trips"][0]["summary"]
        assert out["reason"] is None

    def test_block_log_trips_carry_threshold_and_observed(self, tmp_path):
        now = datetime.now(timezone.utc)
        log_path = tmp_path / "risk_gate_blocks.jsonl"
        log_path.write_text(
            json.dumps({
                "check_name": "daily_loss_limit",
                "strategy_id": "momentum",
                "threshold": 0.05,
                "observed": 0.07,
                "timestamp": now.isoformat(),
            }) + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            out = obs.circuit_breaker_summary()
        assert out["counts"] == {"critical": 1, "warning": 0, "total": 1}
        trip = out["trips"][0]
        assert trip["name"] == "daily_loss_limit"
        assert trip["severity"] == "CRITICAL"
        assert trip["threshold"] == pytest.approx(0.05)
        assert trip["observed"] == pytest.approx(0.07)
        assert trip["triggered_at"] is not None

    def test_old_blocks_outside_window_are_dropped(self, tmp_path):
        stale = datetime.now(timezone.utc) - timedelta(hours=48)
        log_path = tmp_path / "risk_gate_blocks.jsonl"
        log_path.write_text(
            json.dumps({
                "check_name": "max_correlation",
                "symbol": "AMD",
                "timestamp": stale.isoformat(),
            }) + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            out = obs.circuit_breaker_summary()
        assert out["trips"] == []
        assert out["counts"] == {"critical": 0, "warning": 0, "total": 0}
        assert out["reason"]

    def test_missing_threshold_never_leaks_a_fabricated_nan(self, tmp_path):
        """Regression companion to tests/test_circuit_breakers.py's own NaN
        test — confirms the fix is actually visible through this composite
        reader's full round-trip, not just at shared.circuit_breakers directly."""
        now = datetime.now(timezone.utc)
        log_path = tmp_path / "risk_gate_blocks.jsonl"
        log_path.write_text(
            json.dumps({
                "check_name": "portfolio_heat",
                "timestamp": now.isoformat(),
            }) + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            out = obs.circuit_breaker_summary()
        trip = out["trips"][0]
        assert trip["threshold"] is None
        assert "nan" not in trip["summary"].lower()

    def test_import_failure_degrades_to_empty(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch(
                "shared.circuit_breakers.collect_circuit_breaker_trips",
                side_effect=RuntimeError("boom"),
            ):
                out = obs.circuit_breaker_summary()
        assert out["trips"] == []
        assert out["counts"] == {"critical": 0, "warning": 0, "total": 0}
        assert out["reason"]


# ---------------------------------------------------------------------------
# system_telemetry_summary — host + current-process CPU/memory/disk snapshot
# (calls shared.observability_telemetry.collect_system_telemetry directly; see
# tests/test_observability_telemetry.py for the underlying psutil-sampling
# logic itself).
# ---------------------------------------------------------------------------


class TestSystemTelemetrySummary:
    def test_warm_path_maps_every_field(self):
        from shared.observability_telemetry import SystemTelemetry

        sampled_at = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)
        fake = SystemTelemetry(
            cpu_percent=12.5, cpu_count_logical=8, load_avg_1m=1.75,
            memory_percent=54.0, memory_used_bytes=1_000, memory_total_bytes=2_000,
            disk_percent=30.0, disk_used_bytes=3_000, disk_total_bytes=10_000,
            process_rss_bytes=500, process_cpu_percent=2.5, process_threads=4,
            sampled_at=sampled_at, psutil_available=True,
        )
        with mock.patch(
            "shared.observability_telemetry.collect_system_telemetry", return_value=fake
        ):
            out = obs.system_telemetry_summary()

        assert out["psutil_available"] is True
        assert out["cpu_percent"] == pytest.approx(12.5)
        assert out["cpu_count_logical"] == 8
        assert out["load_avg_1m"] == pytest.approx(1.75)
        assert out["memory_percent"] == pytest.approx(54.0)
        assert out["memory_used_bytes"] == 1_000
        assert out["memory_total_bytes"] == 2_000
        assert out["disk_percent"] == pytest.approx(30.0)
        assert out["disk_used_bytes"] == 3_000
        assert out["disk_total_bytes"] == 10_000
        assert out["process_rss_bytes"] == 500
        assert out["process_cpu_percent"] == pytest.approx(2.5)
        assert out["process_threads"] == 4
        assert out["sampled_at"] == sampled_at.isoformat()
        assert out["reason"] is None

    def test_psutil_unavailable_degrades_to_honest_none(self):
        """Mirrors shared.observability_telemetry._nan_telemetry's own NaN/-1
        shape -- must round-trip to None here, never a fabricated 0."""
        from shared.observability_telemetry import SystemTelemetry

        nan = float("nan")
        fake = SystemTelemetry(
            cpu_percent=nan, cpu_count_logical=-1, load_avg_1m=nan,
            memory_percent=nan, memory_used_bytes=-1, memory_total_bytes=-1,
            disk_percent=nan, disk_used_bytes=-1, disk_total_bytes=-1,
            process_rss_bytes=-1, process_cpu_percent=nan, process_threads=-1,
            sampled_at=datetime.now(timezone.utc), psutil_available=False,
        )
        with mock.patch(
            "shared.observability_telemetry.collect_system_telemetry", return_value=fake
        ):
            out = obs.system_telemetry_summary()

        assert out["psutil_available"] is False
        assert out["cpu_percent"] is None
        assert out["cpu_count_logical"] is None
        assert out["memory_used_bytes"] is None
        assert out["process_rss_bytes"] is None
        assert out["sampled_at"] is None
        assert out["reason"]

    def test_sampling_exception_degrades_to_empty(self):
        with mock.patch(
            "shared.observability_telemetry.collect_system_telemetry",
            side_effect=RuntimeError("boom"),
        ):
            out = obs.system_telemetry_summary()
        assert out["psutil_available"] is False
        assert out["cpu_percent"] is None
        assert out["reason"]

    def test_import_failure_degrades_to_empty(self):
        with mock.patch.dict("sys.modules", {"shared.observability_telemetry": None}):
            out = obs.system_telemetry_summary()
        assert out["psutil_available"] is False
        assert out["reason"]


# ---------------------------------------------------------------------------
# latency_heatmap_summary — market_data_latency.py's in-process ring buffer
# ---------------------------------------------------------------------------


class TestLatencyHeatmapSummary:
    def test_tracking_disabled_is_honest_empty(self):
        with mock.patch.object(settings, "MARKET_DATA_LATENCY_TRACKING_ENABLED", False):
            out = obs.latency_heatmap_summary()
        assert out["tracking_enabled"] is False
        assert out["rows"] == []
        assert out["count"] == 0
        assert out["p50"] is None
        assert out["reason"]

    def test_tracking_enabled_but_no_samples_yet_is_honest_empty(self):
        import market_data_latency

        market_data_latency.get_ring().clear()
        with mock.patch.object(settings, "MARKET_DATA_LATENCY_TRACKING_ENABLED", True):
            out = obs.latency_heatmap_summary()
        assert out["tracking_enabled"] is True
        assert out["rows"] == []
        assert out["reason"]

    def test_warm_path_surfaces_recorded_samples_newest_first(self):
        import market_data_latency

        market_data_latency.get_ring().clear()
        now = datetime.now(timezone.utc)
        market_data_latency.record_quote_latency("AAPL", "fmp", now - timedelta(seconds=5), False)
        market_data_latency.record_quote_latency("MSFT", "fmp", now - timedelta(seconds=1), True)

        with mock.patch.object(settings, "MARKET_DATA_LATENCY_TRACKING_ENABLED", True):
            out = obs.latency_heatmap_summary()

        assert out["tracking_enabled"] is True
        assert out["reason"] is None
        assert out["count"] == 2
        assert out["p50"] is not None
        # Newest first.
        assert out["rows"][0]["symbol"] == "MSFT"
        assert out["rows"][1]["symbol"] == "AAPL"
        assert out["rows"][1]["is_stale"] is False
        assert out["rows"][0]["is_stale"] is True
        assert out["worst_symbol"] == "AAPL"  # the older, higher-latency sample

    def test_respects_limit(self):
        import market_data_latency

        market_data_latency.get_ring().clear()
        now = datetime.now(timezone.utc)
        for i in range(5):
            market_data_latency.record_quote_latency(f"SYM{i}", "fmp", now - timedelta(seconds=i), False)

        with mock.patch.object(settings, "MARKET_DATA_LATENCY_TRACKING_ENABLED", True):
            out = obs.latency_heatmap_summary(limit=2)

        assert len(out["rows"]) == 2

    def test_module_import_failure_degrades_to_empty(self):
        with mock.patch.object(settings, "MARKET_DATA_LATENCY_TRACKING_ENABLED", True):
            with mock.patch.dict("sys.modules", {"market_data_latency": None}):
                out = obs.latency_heatmap_summary()
        assert out["rows"] == []
        assert out["reason"]


# ---------------------------------------------------------------------------
# log_aggregation — bounded, parsed tail of logs/investyo.log
# ---------------------------------------------------------------------------


class TestLogAggregation:
    def test_missing_file_is_honest_empty(self, tmp_path):
        missing = tmp_path / "investyo.log"
        with mock.patch("shared.orchestrator_runner.TELEMETRY_LOG_PATH", missing):
            out = obs.log_aggregation()
        assert out["entries"] == []
        assert out["total_lines"] == 0
        assert out["returned_count"] == 0
        assert out["tally"] == {
            "CRITICAL": 0, "ERROR": 0, "WARNING": 0, "INFO": 0, "DEBUG": 0, "UNPARSED": 0,
        }
        assert out["systemic_count"] == 0
        assert out["symbol_specific_count"] == 0
        assert out["reason"]
        assert str(missing) in out["reason"]

    def test_warm_path_tallies_and_classifies(self, tmp_path):
        log_path = tmp_path / "investyo.log"
        lines = [
            "2026-07-26 08:40:28,615  INFO      main_orchestrator — Cycle started",
            "2026-07-26 08:40:29,001  WARNING   data_engine — Dead-lettered HKIT at stage=strategy",
            "2026-07-26 08:40:29,500  CRITICAL  data_engine — FRED unavailable, macro fetch aborted",
            "2026-07-26 08:40:30,000  ERROR     strategy_engine — for symbol AAPL: model missing",
        ]
        log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        with mock.patch("shared.orchestrator_runner.TELEMETRY_LOG_PATH", log_path):
            out = obs.log_aggregation(limit=10)

        assert out["reason"] is None
        assert out["total_lines"] == 4
        assert out["returned_count"] == 4
        assert out["tally"]["INFO"] == 1
        assert out["tally"]["WARNING"] == 1
        assert out["tally"]["CRITICAL"] == 1
        assert out["tally"]["ERROR"] == 1
        # "Dead-lettered HKIT..." and "for symbol AAPL..." are symbol-specific;
        # the FRED CRITICAL line is systemic.
        assert out["symbol_specific_count"] == 2
        assert out["systemic_count"] == 1
        assert out["entries"][0]["level"] == "INFO"
        assert out["entries"][0]["message"] == "Cycle started"
        assert out["entries"][-1]["level"] == "ERROR"
        assert out["log_path"] == str(log_path)

    def test_limit_trims_returned_entries_but_not_the_tally(self, tmp_path):
        log_path = tmp_path / "investyo.log"
        lines = [
            f"2026-07-26 08:40:{i:02d},000  INFO      main — line {i}" for i in range(10)
        ]
        log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        with mock.patch("shared.orchestrator_runner.TELEMETRY_LOG_PATH", log_path):
            out = obs.log_aggregation(limit=3)

        assert out["total_lines"] == 10
        assert out["tally"]["INFO"] == 10
        assert out["returned_count"] == 3
        assert len(out["entries"]) == 3
        # Most-recent-last ordering preserved (matches the legacy panel).
        assert out["entries"][-1]["message"] == "line 9"

    def test_unparseable_lines_are_kept_as_unparsed(self, tmp_path):
        log_path = tmp_path / "investyo.log"
        log_path.write_text(
            "2026-07-26 08:40:28,615  INFO      main — Traceback follows\n"
            "  File \"main.py\", line 12, in <module>\n",
            encoding="utf-8",
        )
        with mock.patch("shared.orchestrator_runner.TELEMETRY_LOG_PATH", log_path):
            out = obs.log_aggregation()
        assert out["total_lines"] == 2
        assert out["tally"]["UNPARSED"] == 1
        assert out["entries"][-1]["parsed"] is False
        assert out["entries"][-1]["level"] is None

    def test_import_failure_degrades_to_empty(self):
        with mock.patch.dict("sys.modules", {"shared.observability_telemetry": None}):
            out = obs.log_aggregation()
        assert out["entries"] == []
        assert out["reason"]

    def test_read_log_tail_exception_degrades_to_empty(self, tmp_path):
        log_path = tmp_path / "investyo.log"
        log_path.write_text("irrelevant", encoding="utf-8")
        with mock.patch("shared.orchestrator_runner.TELEMETRY_LOG_PATH", log_path):
            with mock.patch(
                "shared.observability_telemetry.read_log_tail",
                side_effect=OSError("disk error"),
            ):
                out = obs.log_aggregation()
        assert out["entries"] == []
        assert out["reason"]


# ---------------------------------------------------------------------------
# observability_summary — composite, independent-degradation contract
# ---------------------------------------------------------------------------


class TestObservabilitySummary:
    def test_all_sections_present(self, tmp_path):
        class _Store:
            def account_snapshot_history(self, since=None):
                return pd.DataFrame()

        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch("data.historical_store.HistoricalStore", return_value=_Store()):
                with mock.patch(
                    "forecasting.forecast_tracker.ForecastTracker",
                    side_effect=RuntimeError("unavailable"),
                ):
                    out = obs.observability_summary()

        assert set(out) == {
            "portfolio_risk", "portfolio_heat", "equity_curve", "regime",
            "forecast_skill", "forecast_skill_by_symbol", "risk_gate_blocks",
            "circuit_breakers", "system_telemetry", "latency_heatmap",
            "sizing_cap_audit", "heartbeat", "strategy_pnl",
        }

    def test_one_section_failure_never_blocks_the_others(self, tmp_path):
        """A crashing HistoricalStore must not prevent regime/risk-gate-block
        sections (which don't depend on it) from rendering their own data."""
        log_path = tmp_path / "risk_gate_blocks.jsonl"
        log_path.write_text(json.dumps({"symbol": "AAPL"}), encoding="utf-8")
        snapshot = {"timestamp": "t", "market_regime": "RISK ON", "sahm_rule": 0.1}

        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch(
                "data.historical_store.HistoricalStore",
                side_effect=RuntimeError("db locked"),
            ):
                with mock.patch(
                    "forecasting.forecast_tracker.ForecastTracker",
                    side_effect=RuntimeError("unavailable"),
                ):
                    out = obs.observability_summary(snapshot=snapshot)

        # The three DB-dependent sections degrade honestly...
        assert out["portfolio_risk"]["reason"]
        assert out["portfolio_heat"]["heat_pct"] is None
        assert out["portfolio_heat"]["reason"]
        assert out["equity_curve"]["points"] == []
        assert out["forecast_skill"]["reason"]
        # ...while the sections independent of HistoricalStore/ForecastTracker
        # still work.
        assert out["regime"]["market_regime"] == "RISK ON"
        assert out["regime"]["reason"] is None
        assert out["risk_gate_blocks"]["count"] == 1
        # circuit_breakers also reads risk_gate_blocks.jsonl directly (via
        # shared.circuit_breakers), independent of HistoricalStore/ForecastTracker
        # too -- the fixture's block has no "check_name", so it's skipped, but
        # the section still degrades honestly rather than raising.
        assert out["circuit_breakers"]["trips"] == []
        assert out["circuit_breakers"]["reason"]


# ---------------------------------------------------------------------------
# sizing_cap_audit_summary — reuses sizing.cap_audit_store.CapAuditStore
# directly.
# ---------------------------------------------------------------------------


class TestSizingCapAuditSummary:
    def test_audit_disabled_is_honest_empty(self):
        with mock.patch.object(settings, "SIZING_CAP_AUDIT_ENABLED", False):
            out = obs.sizing_cap_audit_summary()
        assert out["events"] == []
        assert out["count"] == 0
        assert out["audit_enabled"] is False
        assert "SIZING_CAP_AUDIT_ENABLED" in out["reason"]

    def test_store_unavailable_degrades_to_empty(self):
        with mock.patch.object(settings, "SIZING_CAP_AUDIT_ENABLED", True):
            with mock.patch(
                "sizing.cap_audit_store.CapAuditStore",
                side_effect=RuntimeError("db locked"),
            ):
                out = obs.sizing_cap_audit_summary()
        assert out["events"] == []
        assert out["reason"]

    def test_no_events_yet_is_honest_empty(self):
        class _Store:
            def get_recent(self, limit=100):
                return []

        with mock.patch.object(settings, "SIZING_CAP_AUDIT_ENABLED", True):
            with mock.patch("sizing.cap_audit_store.CapAuditStore", return_value=_Store()):
                out = obs.sizing_cap_audit_summary()
        assert out["events"] == []
        assert out["count"] == 0
        assert out["reason"] and "No cap events" in out["reason"]

    def test_warm_path_reports_events_and_capped_count(self):
        events = [
            {
                "id": 1, "timestamp": "2026-07-30T00:00:00", "cycle_id": "c1",
                "symbol": "AAPL", "strategy_id": None, "raw_weight": 0.3,
                "final_weight": 0.2, "binding_constraint": "kelly_cap", "was_capped": True,
            },
            {
                "id": 2, "timestamp": "2026-07-29T00:00:00", "cycle_id": "c1",
                "symbol": "MSFT", "strategy_id": None, "raw_weight": 0.1,
                "final_weight": 0.1, "binding_constraint": None, "was_capped": False,
            },
        ]

        class _Store:
            def get_recent(self, limit=100):
                return events

        with mock.patch.object(settings, "SIZING_CAP_AUDIT_ENABLED", True):
            with mock.patch.object(settings, "SIZING_CAP_ESCALATION_ENABLED", True):
                with mock.patch("sizing.cap_audit_store.CapAuditStore", return_value=_Store()):
                    out = obs.sizing_cap_audit_summary()
        assert out["events"] == events
        assert out["count"] == 2
        assert out["capped_count"] == 1
        assert out["escalation_enabled"] is True
        assert out["reason"] is None


# ---------------------------------------------------------------------------
# heartbeat_summary — current sample + freshness classification only (no
# fabricated trend/history).
# ---------------------------------------------------------------------------


class TestHeartbeatSummary:
    def test_no_heartbeat_file_is_honest_empty(self):
        with mock.patch("shared.orchestrator_runner.heartbeat_age_seconds", return_value=None):
            out = obs.heartbeat_summary()
        assert out["age_seconds"] is None
        assert out["status"] == "⚪ No heartbeat"
        assert out["history_available"] is False
        assert out["history_note"]
        assert out["reason"]

    def test_fresh_heartbeat_reports_status(self):
        with mock.patch("shared.orchestrator_runner.heartbeat_age_seconds", return_value=12.5):
            out = obs.heartbeat_summary()
        assert out["age_seconds"] == pytest.approx(12.5)
        assert out["status"] == "🟢 Fresh"
        assert out["history_available"] is False
        assert out["reason"] is None

    def test_stale_heartbeat_reports_status(self):
        with mock.patch("shared.orchestrator_runner.heartbeat_age_seconds", return_value=200.0):
            out = obs.heartbeat_summary()
        assert out["status"] == "🔴 Stale"

    def test_import_failure_degrades_to_empty(self):
        with mock.patch.dict(
            "sys.modules",
            {"shared.orchestrator_runner": None},
        ):
            out = obs.heartbeat_summary()
        assert out["age_seconds"] is None
        assert out["history_available"] is False
        assert out["reason"]


# ---------------------------------------------------------------------------
# strategy_pnl_summary — the FUNCTIONAL replacement for the legacy Streamlit
# section, which is dead code against real data (groups by a "strategy_id"
# column the Trade model has never had).
# ---------------------------------------------------------------------------


def _closed_trades_df(rows):
    return pd.DataFrame(rows)


class TestStrategyPnlSummary:
    def test_store_unavailable_degrades_to_empty(self):
        with mock.patch(
            "transactions_store.TransactionsStore", side_effect=RuntimeError("db locked")
        ):
            out = obs.strategy_pnl_summary()
        assert out["rows"] == []
        assert out["total_realized_pnl"] is None
        assert out["reason"]

    def test_no_closed_trades_is_honest_empty(self):
        class _Store:
            def closed_trades_df(self):
                return pd.DataFrame()

        with mock.patch("transactions_store.TransactionsStore", return_value=_Store()):
            out = obs.strategy_pnl_summary()
        assert out["rows"] == []
        assert out["reason"] and "No closed trades" in out["reason"]

    def test_warm_path_groups_by_strategy_and_derives_pnl(self):
        rows = [
            {
                "trade_id": 1, "symbol": "AAPL", "side": "long",
                "entry_price": 100.0, "exit_price": 110.0, "shares": 10.0,
                "exit_ts": "2026-07-01", "strategy": "momentum",
            },
            {
                "trade_id": 2, "symbol": "MSFT", "side": "short",
                "entry_price": 200.0, "exit_price": 190.0, "shares": 5.0,
                "exit_ts": "2026-07-02", "strategy": "momentum",
            },
            {
                "trade_id": 3, "symbol": "TSLA", "side": "long",
                "entry_price": 300.0, "exit_price": 290.0, "shares": 2.0,
                "exit_ts": "2026-07-03", "strategy": None,
            },
        ]

        class _Store:
            def closed_trades_df(self):
                return _closed_trades_df(rows)

        with mock.patch("transactions_store.TransactionsStore", return_value=_Store()):
            out = obs.strategy_pnl_summary()

        assert out["reason"] is None
        by_id = {r["strategy_id"]: r for r in out["rows"]}
        # long AAPL: (110-100)*10 = 100; short MSFT: (190-200)*5*-1 = 50 -> momentum = 150
        assert by_id["momentum"]["realized_pnl"] == pytest.approx(150.0)
        assert by_id["momentum"]["trade_count"] == 2
        # untagged TSLA: (290-300)*2 = -20, grouped under strategy_id=None, never dropped
        assert by_id[None]["realized_pnl"] == pytest.approx(-20.0)
        assert by_id[None]["trade_count"] == 1
        assert out["total_realized_pnl"] == pytest.approx(130.0)

    def test_missing_price_fields_are_dropped_not_fatal(self):
        rows = [
            {
                "trade_id": 1, "symbol": "AAPL", "side": "long",
                "entry_price": None, "exit_price": 110.0, "shares": 10.0,
                "exit_ts": "2026-07-01", "strategy": "momentum",
            },
        ]

        class _Store:
            def closed_trades_df(self):
                return _closed_trades_df(rows)

        with mock.patch("transactions_store.TransactionsStore", return_value=_Store()):
            out = obs.strategy_pnl_summary()
        assert out["rows"] == []
        assert out["reason"]


class TestForecastSectionCache:
    """observability_summary reuses the two forecast-skill sections (each runs
    several full scans of forecast_errors) for a short TTL."""

    def _patch(self, monkeypatch, reason=None):
        # These tests count the inner forecast-section builds, so the outer
        # 10 s whole-payload cache (covered in
        # tests/test_api_bottlenecks_2026_11_24.py) is switched off here.
        monkeypatch.setattr(obs, "_SUMMARY_TTL_SECONDS", 0.0)
        calls = {"portfolio": 0, "by_symbol": 0}

        def _portfolio(h):
            calls["portfolio"] += 1
            return {"horizon_days": h, "reason": reason}

        def _by_symbol(snap, h):
            calls["by_symbol"] += 1
            return {"horizon_days": h, "rows": [], "reason": reason}

        monkeypatch.setattr(obs, "portfolio_forecast_skill", _portfolio)
        monkeypatch.setattr(obs, "forecast_skill_by_symbol_summary", _by_symbol)
        return calls

    def test_second_call_is_served_from_cache(self, monkeypatch):
        calls = self._patch(monkeypatch)
        snap = {"timestamp": "t1", "signals": [{"symbol": "AAPL"}]}
        obs.observability_summary(snapshot=snap)
        obs.observability_summary(snapshot=snap)
        assert calls == {"portfolio": 1, "by_symbol": 1}

    def test_new_snapshot_or_horizon_misses(self, monkeypatch):
        calls = self._patch(monkeypatch)
        obs.observability_summary(snapshot={"timestamp": "t1", "signals": []})
        obs.observability_summary(snapshot={"timestamp": "t2", "signals": []})
        obs.observability_summary(snapshot={"timestamp": "t2", "signals": []}, horizon_days=10)
        assert calls == {"portfolio": 2, "by_symbol": 3}

    def test_degraded_result_is_not_cached(self, monkeypatch):
        calls = self._patch(monkeypatch, reason="No forecast history yet")
        obs.observability_summary(snapshot=None)
        obs.observability_summary(snapshot=None)
        assert calls == {"portfolio": 2, "by_symbol": 2}

    def test_expired_entry_is_rebuilt(self, monkeypatch):
        calls = self._patch(monkeypatch)
        monkeypatch.setattr(obs, "_FORECAST_SECTION_TTL_SECONDS", 0.0)
        obs.observability_summary(snapshot=None)
        obs.observability_summary(snapshot=None)
        assert calls == {"portfolio": 2, "by_symbol": 2}


class TestObservabilityCountsNonOverlappingOutcomes:
    """The observability aggregates judge maturity like get_skill_weights:
    20 consecutive daily h=30 rows are ONE independent outcome, not 20
    (2026-11-19 review, finding 12)."""

    def test_consecutive_daily_rows_are_one_outcome(self, tmp_path):
        db_path = tmp_path / "forecasts.db"
        now = datetime.now(timezone.utc)
        rows = []
        for j in range(20):
            ts = _iso(now - timedelta(days=5 + j))
            rows.append(("AAPL", "arima", 30, ts, 100.0, 100.5, 0.25, ts))
            rows.append(("AAPL", "monte_carlo_median", 30, ts, 100.0, 104.0, 16.0, ts))  # blend-eligible MC model since 2026-12
        _make_forecast_db(db_path, rows)

        with mock.patch(
            "forecasting.forecast_tracker.ForecastTracker",
            side_effect=_tracker_factory_for(db_path),
        ):
            portfolio = obs.portfolio_forecast_skill(horizon_days=30, window_days=90, min_obs=10)
            by_symbol = obs.forecast_skill_by_symbol_summary(
                snapshot=_snapshot_with_symbols(["AAPL"]), horizon_days=30,
                window_days=90, min_obs=10,
            )

        # 20 raw rows each would clear min_obs=10 and skill-weight arima far
        # above monte_carlo; as ONE independent outcome each, neither is
        # mature, so the blend cold-starts to equal weights.
        assert portfolio["n_by_model"] == {"arima": 1, "monte_carlo_median": 1}
        assert portfolio["skill_weights"] == {
            "arima": pytest.approx(0.5), "monte_carlo_median": pytest.approx(0.5),
        }
        row = by_symbol["rows"][0]
        assert row["n_by_model"] == {"arima": 1, "monte_carlo_median": 1}
        assert row["skill_weights"] == {
            "arima": pytest.approx(0.5), "monte_carlo_median": pytest.approx(0.5),
        }
        # Raw row counts are still reported as "completed".
        assert portfolio["completed"] == 40
