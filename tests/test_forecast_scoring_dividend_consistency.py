"""
tests/test_forecast_scoring_dividend_consistency.py
===================================================
Forecast-ledger scoring is measured inside ONE bar series (2026-11-25,
``docs/known_issues/forecast_scoring_dividend_readjustment_2026_11.md``).

``price_bars`` holds dividend-adjusted closes that the vendor rescales after
every ex-date, while a ledger row's origin (the naive price) and forecast stay
raw. Scoring a raw origin against a later-rescaled due-date bar understated
every realized move by the dividends paid since. The tracker now scores
``origin * close(due) / close(reference)``, where the reference is the stored
close the origin corresponds to.

Covers: ``_reference_close`` (after close / pre-market / mid-session /
weekend), ``_consistent_due_price``, ``plan_actuals`` on re-adjusted and on
unadjusted bars (no change for the latter), ``plan_rescore`` /
``apply_rescore`` (scored rows only, unresolved rows untouched, squared error
recomputed), ``scripts/rescore_forecast_ledger.py`` (dry run writes nothing,
``--write`` applies, exit codes) and the Prophet weight default.

Offline: every ledger is a temp SQLite file; bars are passed in.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pandas as pd
import pytest

from forecasting.forecast_tracker import (
    MODEL_ARIMA,
    MODEL_NAIVE,
    UNSCORABLE_ORIGIN_BELOW_MIN,
    ForecastTracker,
    _consistent_due_price,
    _reference_close,
)
from scripts import rescore_forecast_ledger as rfl

# 19:30 ET on Thu 2026-10-01 (after the close); h=10 -> due Thu 2026-10-15.
AFTER_CLOSE = datetime(2026, 10, 1, 23, 30, tzinfo=timezone.utc)
# 11:00 ET on the same day (mid-session).
MID_SESSION = datetime(2026, 10, 1, 15, 0, tzinfo=timezone.utc)
# 07:00 ET on the same day (pre-market).
PRE_MARKET = datetime(2026, 10, 1, 11, 0, tzinfo=timezone.utc)
AS_OF = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)


def _closes(points):
    return pd.Series([p for _, p in points], index=pd.to_datetime([d for d, _ in points]))


def _bars(points):
    return pd.DataFrame({"Close": [p for _, p in points]},
                        index=pd.to_datetime([d for d, _ in points]))


def _tracker(tmp_path, name="ledger.db"):
    return ForecastTracker(db_path=str(tmp_path / name))


def _rows(db, sql, params=()):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(sql, params).fetchall()


# A 5% dividend went ex AFTER the due date: the vendor rescaled every earlier
# close by 0.95. Raw prices: 10.00 on 10-01, 10.50 on 10-15 (+5%).
READJUSTED = [("2026-09-30", 9.405), ("2026-10-01", 9.50), ("2026-10-15", 9.975)]
# The same history before the re-adjustment (raw == stored).
UNADJUSTED = [("2026-09-30", 9.90), ("2026-10-01", 10.00), ("2026-10-15", 10.50)]


class TestReferenceClose:
    def test_after_close_uses_the_forecast_days_own_bar(self):
        c = _closes(UNADJUSTED)
        assert _reference_close(c, AFTER_CLOSE.isoformat(), "2026-10-01") == 10.00

    def test_pre_market_uses_the_prior_close(self):
        c = _closes(UNADJUSTED)
        assert _reference_close(c, PRE_MARKET.isoformat(), "2026-10-01") == 9.90

    def test_mid_session_has_no_reference(self):
        """A mid-session price matches no stored close: no scale can be
        measured, so there is no reference (never a later bar)."""
        c = _closes(UNADJUSTED)
        assert _reference_close(c, MID_SESSION.isoformat(), "2026-10-01") is None

    def test_weekend_stamp_uses_the_last_close_before_it(self):
        c = _closes([("2026-10-02", 10.0), ("2026-10-05", 11.0)])
        sat_noon = datetime(2026, 10, 3, 16, 0, tzinfo=timezone.utc).isoformat()
        assert _reference_close(c, sat_noon, "2026-10-03") == 10.0

    def test_never_a_bar_after_the_forecast_day(self):
        c = _closes([("2026-10-02", 12.0)])
        assert _reference_close(c, PRE_MARKET.isoformat(), "2026-10-01") is None

    def test_missing_inputs_are_none(self):
        assert _reference_close(None, AFTER_CLOSE.isoformat(), "2026-10-01") is None
        assert _reference_close(_closes(UNADJUSTED), "not a time", "2026-10-01") is None
        assert _reference_close(_closes(UNADJUSTED), AFTER_CLOSE.isoformat(), None) is None


class TestConsistentDuePrice:
    def test_exact_origin_is_rescaled_into_the_forecast_day_scale(self):
        assert _consistent_due_price(9.975, 10.0, "naive_same_cycle", 9.5) == pytest.approx(10.5)

    def test_bar_proxy_origin_and_missing_reference_keep_the_plain_close(self):
        assert _consistent_due_price(9.975, 9.5, "bar_close", 9.5) == 9.975
        assert _consistent_due_price(9.975, 10.0, "origin_price", None) == 9.975
        assert _consistent_due_price(9.975, None, "origin_price", 9.5) == 9.975
        assert _consistent_due_price(9.975, 10.0, None, 9.5) == 9.975


class TestPlanActuals:
    def test_readjusted_bars_score_the_true_move(self, tmp_path):
        t = _tracker(tmp_path)
        t.record_forecasts("DIVY", 10, {MODEL_ARIMA: 10.2, MODEL_NAIVE: 10.0}, AFTER_CLOSE)
        plan = t.plan_actuals("DIVY", 10, AS_OF, bars=_bars(READJUSTED))
        assert sorted(plan["score"].values()) == pytest.approx([10.5, 10.5])
        assert t.update_actuals("DIVY", 10, None, AS_OF, bars=_bars(READJUSTED)) == 2
        (actual, sq), = _rows(t._db_path, "SELECT actual_price, squared_error FROM forecast_errors "
                                          "WHERE model_name = ?", (MODEL_ARIMA,))
        assert actual == pytest.approx(10.5)
        assert sq == pytest.approx((10.5 - 10.2) ** 2)

    def test_unadjusted_bars_are_scored_exactly_as_before(self, tmp_path):
        t = _tracker(tmp_path)
        t.record_forecasts("PLAIN", 10, {MODEL_ARIMA: 10.2, MODEL_NAIVE: 10.0}, AFTER_CLOSE)
        plan = t.plan_actuals("PLAIN", 10, AS_OF, bars=_bars(UNADJUSTED))
        assert sorted(plan["score"].values()) == pytest.approx([10.5, 10.5])

    def test_mid_session_forecast_keeps_the_plain_due_close(self, tmp_path):
        t = _tracker(tmp_path)
        t.record_forecasts("MID", 10, {MODEL_ARIMA: 10.2, MODEL_NAIVE: 10.03}, MID_SESSION)
        plan = t.plan_actuals("MID", 10, AS_OF, bars=_bars(UNADJUSTED))
        assert sorted(plan["score"].values()) == pytest.approx([10.5, 10.5])


def _scored_ledger(tmp_path, stored_actual):
    """One after-close arima+naive pair, already scored with ``stored_actual``
    (as an old scoring rule would have)."""
    t = _tracker(tmp_path)
    t.record_forecasts("DIVY", 10, {MODEL_ARIMA: 10.2, MODEL_NAIVE: 10.0}, AFTER_CLOSE)
    with closing(sqlite3.connect(t._db_path)) as conn:
        conn.execute("UPDATE forecast_errors SET actual_price = ?, "
                     "squared_error = (? - forecast_price) * (? - forecast_price)",
                     (stored_actual, stored_actual, stored_actual))
        conn.commit()
    return t


class TestPlanRescore:
    def test_wrong_stored_actuals_are_planned_and_applied(self, tmp_path):
        t = _scored_ledger(tmp_path, 9.975)  # scored against the rescaled bar
        plan = t.plan_rescore("DIVY", bars=_bars(READJUSTED))
        assert plan["checked"] == 2 and plan["unresolved"] == []
        assert sorted(plan["rescore"].values()) == pytest.approx([10.5, 10.5])
        _model, h, old, new = plan["changes"][next(iter(plan["changes"]))]
        assert h == 10 and old == pytest.approx(9.975) and new == pytest.approx(10.5)
        assert t.apply_rescore(plan["rescore"]) == 2
        rows = _rows(t._db_path, "SELECT model_name, actual_price, squared_error FROM forecast_errors")
        for name, actual, sq in rows:
            assert actual == pytest.approx(10.5)
            fp = 10.2 if name == MODEL_ARIMA else 10.0
            assert sq == pytest.approx((10.5 - fp) ** 2)
        # Idempotent: nothing left to change.
        assert t.plan_rescore("DIVY", bars=_bars(READJUSTED))["rescore"] == {}

    def test_correct_actuals_are_left_alone(self, tmp_path):
        t = _scored_ledger(tmp_path, 10.5)
        plan = t.plan_rescore("DIVY", bars=_bars(READJUSTED))
        assert plan["rescore"] == {} and plan["checked"] == 2

    def test_missing_due_bar_is_unresolved_and_untouched(self, tmp_path):
        t = _scored_ledger(tmp_path, 9.0)
        plan = t.plan_rescore("DIVY", bars=_bars(READJUSTED[:2]))
        assert plan["rescore"] == {} and len(plan["unresolved"]) == 2
        assert {r[0] for r in _rows(t._db_path, "SELECT actual_price FROM forecast_errors")} == {9.0}

    def test_pending_and_unscorable_rows_are_not_candidates(self, tmp_path):
        t = _tracker(tmp_path)
        t.record_forecasts("DIVY", 10, {MODEL_ARIMA: 10.2, MODEL_NAIVE: 10.0}, AFTER_CLOSE)
        assert t.plan_rescore("DIVY", bars=_bars(READJUSTED))["checked"] == 0  # pending
        with closing(sqlite3.connect(t._db_path)) as conn:
            conn.execute("UPDATE forecast_errors SET actual_price = 9.0, squared_error = NULL, "
                         "unscorable_reason = ?", (UNSCORABLE_ORIGIN_BELOW_MIN,))
            conn.commit()
        assert t.plan_rescore("DIVY", bars=_bars(READJUSTED))["checked"] == 0
        assert t.apply_rescore({1: 10.5, 2: 10.5}) == 0

    def test_apply_rescore_ignores_bad_prices(self, tmp_path):
        t = _scored_ledger(tmp_path, 9.975)
        assert t.apply_rescore({1: float("nan"), 2: -1.0}) == 0
        assert t.apply_rescore({}) == 0


class TestRescoreScript:
    def _loader(self, points):
        def _load(symbol):
            return _bars(points)
        return _load

    def test_dry_run_writes_nothing(self, tmp_path):
        t = _scored_ledger(tmp_path, 9.975)
        report = rfl.run(t._db_path, bars_loader=self._loader(READJUSTED))
        assert report["mode"] == "dry_run" and report["reason"] is None
        assert report["totals"]["would_change"] == 2
        assert report["by_model_horizon"]["arima|10"]["would_change"] == 1
        assert {r[0] for r in _rows(t._db_path, "SELECT actual_price FROM forecast_errors")} == {9.975}
        assert "would change" in rfl.render_text(report)

    def test_write_applies(self, tmp_path):
        t = _scored_ledger(tmp_path, 9.975)
        report = rfl.run(t._db_path, write=True, bars_loader=self._loader(READJUSTED))
        assert report["totals"]["changed"] == 2 and report["errors"] == {}
        assert {round(r[0], 6) for r in _rows(t._db_path, "SELECT actual_price FROM forecast_errors")} == {10.5}

    def test_synthetic_bars_are_skipped(self, tmp_path):
        t = _scored_ledger(tmp_path, 9.975)
        report = rfl.run(t._db_path, bars_loader=self._loader([("2026-10-01", 10.0), ("2026-10-15", 10.0)]))
        assert report["skipped_synthetic"] == ["DIVY"]

    def test_unreadable_ledger_exits_2(self, tmp_path, capsys):
        missing = str(tmp_path / "nope" / "ledger.db")
        assert rfl.main(["--db", missing]) == 2
        assert "NOT RUN" in capsys.readouterr().out


def test_prophet_weight_defaults_to_zero():
    """Prophet was 1.41x naive's error on the live ledger (2026-11-25): its
    default blend weight is 0 (it still runs and is still recorded)."""
    from settings import Settings

    assert Settings.model_fields["FORECAST_PROPHET_WEIGHT"].default == 0.0
