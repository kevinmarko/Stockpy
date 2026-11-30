"""
tests/test_evaluation_engine_review_fixes_2026_11_19.py
=======================================================
Regressions for three 2026-11-19 review findings in ``evaluation_engine.py``:

  * Finding 4 -- the heat-limit halt no longer fails OPEN when one held
    position is unmeasured. Reported ``Portfolio_Heat`` stays NaN (the full
    heat is unknown), but the halt acts on the measured part plus a
    worst-case bound (whole position lost) for an unstopped position, and
    fails closed on a held position whose size is unknown while the rest of
    the book is measured. An all-unknown book keeps the documented neutral.
  * Finding 10 -- ``_exchange_date`` decides "date-only" from the ORIGINAL
    input: an aware timestamp that lands on 00:00:00 UTC (a 19:00 ET
    after-hours fill) stays on its own New York session; a genuine date-only
    value still keeps its date.
  * Finding 11 -- ``CoVaR Proxy`` is NaN (not a fabricated 0.0) when there is
    no VaR or Beta column.

Fully offline; evaluate_portfolio gets an injected duck-typed store (no DB).
"""

from __future__ import annotations

import datetime as dt
import logging
import math

import numpy as np
import pandas as pd
import pytest

from evaluation_engine import EvaluationEngine


class _EmptyStore:
    def get_trade_histories_batch(self, symbols):
        return {}


def _eval(df, equity, limit=0.06):
    return EvaluationEngine(max_portfolio_heat=limit).evaluate_portfolio(
        df, transactions_store=_EmptyStore(), account_equity=equity,
    )


def _book(sizes, stops, signals=None):
    n = len(sizes)
    return pd.DataFrame({
        "Symbol": [f"S{i}" for i in range(n)],
        "position_size": sizes,
        "stop_loss_pct": stops,
        "Action Signal": signals or (["BUY", "STRONG BUY", "HOLD", "BUY"] * n)[:n],
    })


# ---------------------------------------------------------------------------
# Finding 4: heat halt on a partly measured book
# ---------------------------------------------------------------------------

class TestHeatHaltPartlyMeasured:
    EQUITY = 100_000.0

    def test_measured_positions_alone_over_limit_halt_despite_nan_stop(self):
        # Measured: 50k x 0.20 = 10k -> 10% > 6%. One held name has NaN VaR.
        df = _book([50_000.0, 1_000.0, 0.0, 0.0], [0.20, np.nan, 0.05, 0.05])
        out = _eval(df, self.EQUITY)
        assert math.isnan(out["Portfolio_Heat"].iloc[0])  # full heat still unmeasured
        assert out["Action Signal"].tolist() == [
            "AVOID (HEAT LIMIT)", "AVOID (HEAT LIMIT)", "HOLD", "AVOID (HEAT LIMIT)",
        ]

    def test_unstopped_position_counted_at_worst_case_bound(self):
        # Measured 1% + worst case 8k/100k = 8% -> bound 9% > 6% -> halt.
        df = _book([10_000.0, 8_000.0, 0.0, 0.0], [0.10, np.nan, 0.05, 0.05])
        out = _eval(df, self.EQUITY)
        assert math.isnan(out["Portfolio_Heat"].iloc[0])
        assert out["Action Signal"].iloc[0] == "AVOID (HEAT LIMIT)"

    def test_small_unstopped_position_under_bound_does_not_halt(self):
        # Measured 1% + worst case 1k/100k = 1% -> bound 2% <= 6% -> no halt.
        df = _book([10_000.0, 1_000.0, 0.0, 0.0], [0.10, np.nan, 0.05, 0.05])
        out = _eval(df, self.EQUITY)
        assert math.isnan(out["Portfolio_Heat"].iloc[0])
        assert out["Action Signal"].tolist() == ["BUY", "STRONG BUY", "HOLD", "BUY"]

    def test_partial_unknown_size_fails_closed(self):
        # One held position has no price (size NaN) while the rest is measured:
        # its exposure cannot be bounded -> halt (risk_gate's no-mark rule).
        df = _book([1_000.0, np.nan, 0.0, 0.0], [0.01, 0.05, 0.05, 0.05])
        out = _eval(df, self.EQUITY)
        assert math.isnan(out["Portfolio_Heat"].iloc[0])
        assert out["Action Signal"].iloc[0] == "AVOID (HEAT LIMIT)"
        assert out["Action Signal"].iloc[1] == "AVOID (HEAT LIMIT)"

    def test_all_sizes_unknown_keeps_documented_neutral(self):
        df = _book([np.nan] * 3, [0.5, 0.5, 0.5], ["BUY", "STRONG BUY", "HOLD"])
        out = _eval(df, self.EQUITY)
        assert math.isnan(out["Portfolio_Heat"].iloc[0])
        assert out["Action Signal"].tolist() == ["BUY", "STRONG BUY", "HOLD"]

    def test_unknown_equity_keeps_neutral(self):
        df = _book([50_000.0, 1_000.0], [0.20, np.nan], ["BUY", "BUY"])
        out = _eval(df, None)
        assert math.isnan(out["Portfolio_Heat"].iloc[0])
        assert out["Action Signal"].tolist() == ["BUY", "BUY"]

    def test_fully_measured_book_unchanged(self):
        df = _book([50_000.0, 0.0], [0.20, np.nan], ["BUY", "BUY"])
        out = _eval(df, self.EQUITY)
        assert out["Portfolio_Heat"].iloc[0] == pytest.approx(0.10)
        assert out["Action Signal"].tolist() == ["AVOID (HEAT LIMIT)"] * 2

    def test_partial_heat_logged_as_lower_bound_with_unmeasured_count(self, caplog):
        df = _book([10_000.0, 1_000.0, 0.0, 0.0], [0.10, np.nan, 0.05, 0.05])
        with caplog.at_level(logging.WARNING):
            _eval(df, self.EQUITY)
        msgs = " ".join(r.getMessage() for r in caplog.records)
        assert "lower bound" in msgs
        assert "1 held position(s) with no stop" in msgs

    def test_calculate_portfolio_heat_still_nan_for_partial_book(self):
        ee = EvaluationEngine()
        df = pd.DataFrame({"position_size": [10_000.0, 1_000.0], "stop_loss_pct": [0.10, np.nan]})
        assert math.isnan(ee.calculate_portfolio_heat(df, account_equity=self.EQUITY))


# ---------------------------------------------------------------------------
# Finding 10: date-only vs. a real 00:00 UTC instant
# ---------------------------------------------------------------------------

class TestExchangeDateMidnightUtc:
    def _daily(self):
        idx = pd.date_range("2026-11-16", "2026-11-20", freq="D")
        return pd.DataFrame(
            {"High": [101, 102, 103, 104, 105], "Low": [99, 98, 97, 96, 95], "Close": [100] * 5},
            index=idx,
        )

    def test_aware_after_hours_fill_at_utc_midnight_keeps_its_session(self):
        # 19:00 EST on 11-17 == 2026-11-18 00:00:00 UTC.
        hold, bars, entry_utc, _ = EvaluationEngine._hold_period_bars(
            self._daily(), "2026-11-17T19:00:00-05:00", "2026-11-19T15:00:00-05:00",
        )
        assert bars == "daily"
        assert entry_utc == pd.Timestamp("2026-11-18 00:00:00")
        assert hold.index[0] == pd.Timestamp("2026-11-17")
        assert list(hold.index) == list(pd.date_range("2026-11-17", "2026-11-19", freq="D"))

    def test_aware_pandas_timestamp_at_utc_midnight(self):
        ts = pd.Timestamp("2026-11-18 00:00:00", tz="UTC")
        hold = EvaluationEngine._slice_hold_period(self._daily(), ts, "2026-11-19")
        assert hold.index[0] == pd.Timestamp("2026-11-17")

    @pytest.mark.parametrize("entry", [
        "2026-11-18", dt.date(2026, 11, 18), pd.Timestamp("2026-11-18"),
    ])
    def test_genuine_date_only_value_keeps_its_date(self, entry):
        hold = EvaluationEngine._slice_hold_period(self._daily(), entry, "2026-11-19")
        assert list(hold.index) == [pd.Timestamp("2026-11-18"), pd.Timestamp("2026-11-19")]

    def test_exchange_date_helper_direct(self):
        t = pd.Timestamp("2026-11-18 00:00:00")
        assert EvaluationEngine._exchange_date(t) == pd.Timestamp("2026-11-18")
        assert EvaluationEngine._exchange_date(t, was_aware=True) == pd.Timestamp("2026-11-17")

    def test_is_tz_aware(self):
        assert EvaluationEngine._is_tz_aware("2026-11-17T19:00:00-05:00")
        assert EvaluationEngine._is_tz_aware("2026-11-18T00:00:00Z")
        assert not EvaluationEngine._is_tz_aware("2026-11-18")
        assert not EvaluationEngine._is_tz_aware(dt.date(2026, 11, 18))
        assert not EvaluationEngine._is_tz_aware("not a date")


# ---------------------------------------------------------------------------
# Finding 11: CoVaR Proxy NaN when unmeasurable
# ---------------------------------------------------------------------------

class TestCovarProxyUnmeasured:
    def test_no_var_or_beta_is_nan_not_zero(self):
        df = _book([0.0], [0.05], ["HOLD"])
        out = _eval(df, 100_000.0)
        assert out["CoVaR Proxy"].isna().all()

    def test_var_without_beta_is_nan(self):
        df = _book([0.0], [0.05], ["HOLD"])
        df["VaR 95"] = [-0.03]
        out = _eval(df, 100_000.0)
        assert out["CoVaR Proxy"].isna().all()

    def test_var_and_beta_still_computed(self):
        df = _book([0.0], [0.05], ["HOLD"])
        df["VaR 95"] = [-0.03]
        df["Beta"] = [1.5]
        out = _eval(df, 100_000.0)
        assert out["CoVaR Proxy"].iloc[0] == pytest.approx(0.045, abs=1e-9)

    def test_nan_covar_serializes_to_none_downstream(self):
        # main_orchestrator writes "covar_proxy" via reporting.state_snapshot's
        # _safe_float_or_none (= numeric_utils.safe_float): NaN -> None (JSON null).
        from numeric_utils import safe_float

        df = _book([0.0], [0.05], ["HOLD"])
        out = _eval(df, 100_000.0)
        assert safe_float(out["CoVaR Proxy"].iloc[0]) is None


# ---------------------------------------------------------------------------
# Audit f0080: one malformed ledger row must not abort the whole evaluation
# ---------------------------------------------------------------------------

class _BadRowStore:
    """A ledger row whose entry_price is None (float(None) raises) and one with
    mixed-timezone timestamps (pd.to_datetime raises)."""

    def __init__(self, frames):
        self._frames = frames

    def get_trade_histories_batch(self, symbols):
        return self._frames


def _bad_frames():
    # Tagged main_pipeline (an allowlisted model id): evaluate_portfolio runs
    # filter_model_trades before the parsing under test, and untagged rows
    # never count as model trades, so without the tag both frames were
    # dropped and the parsing never ran (batch review 13, br006).
    base = {"side": "long", "exit_ts": None, "exit_price": None, "shares": 1.0,
            "strategy": "main_pipeline"}
    none_price = pd.DataFrame([{**base, "entry_ts": "2026-01-02T10:00:00", "entry_price": None}])
    mixed_tz = pd.DataFrame([{**base, "entry_price": 10.0}, {**base, "entry_price": 11.0}])
    mixed_tz["entry_ts"] = ["2026-01-02T10:00:00+00:00", "2026-01-03T10:00:00-05:00"]
    mixed_tz["entry_ts"] = mixed_tz["entry_ts"].astype(object)
    mixed_tz.loc[0, "entry_ts"] = pd.Timestamp("2026-01-02 10:00", tz="UTC")
    mixed_tz.loc[1, "entry_ts"] = "not-a-timestamp"
    return {"S0": none_price, "S1": mixed_tz}


def test_bad_trade_rows_leave_metrics_nan_and_keep_the_heat_halt(caplog):
    df = _book([50_000.0, 1_000.0, 0.0, 0.0], [0.20, 0.05, 0.05, 0.05])
    with caplog.at_level("WARNING"):
        out = EvaluationEngine(max_portfolio_heat=0.06).evaluate_portfolio(
            df, transactions_store=_BadRowStore(_bad_frames()), account_equity=100_000.0,
        )
    # The rows really reached the parsing (and its dead-letter), for both symbols.
    dead = [r.getMessage() for r in caplog.records if "unusable trade row" in r.getMessage()]
    assert any("unusable trade row for S0" in m for m in dead), dead
    assert any("unusable trade row for S1" in m for m in dead), dead
    for col in ("Entry_Price", "MAE", "MFE", "Edge Ratio"):
        assert out[col].iloc[:2].isna().all(), col
    # The heat-limit halt after the per-symbol loop still ran (10% > 6%).
    assert out["Action Signal"].iloc[0] == "AVOID (HEAT LIMIT)"
