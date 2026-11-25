"""HMM regime: a stopped macro history must not be read out as today's regime.

Regression for engines bug sweep O1 (``docs/known_issues/hmm_regime_stale_macro_history_2026_11.md``).
``build_feature_matrix`` joins SPY with VIXCLS/T10Y2Y and drops incomplete
rows, so a macro history that stopped N days ago made the "latest" HMM row N
days old, and ``compute_hmm_risk_on_probability`` returned a probability for
it with no staleness signal (reproduced: 84 days stale -> 0.788, "bull").

These are perturbation-style tests: the SPY history is fixed and only the
macro history's end date (N days before the SPY end) or the clock moves.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

import macro_engine
from macro_engine import MacroEngine
from settings import settings

SIDECAR = "hmm_regime_calibration.json"


def _et(y, m, d, hh, mm) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)


class _StubMacroEngine:
    """Data engine whose ``fetch_macro_history`` serves a fixed frame."""

    def __init__(self, macro: pd.DataFrame):
        self._macro = macro

    def fetch_macro_history(self) -> pd.DataFrame:
        return self._macro.copy()


def _history(end: str, n: int = 420, seed: int = 7):
    """SPY closes and a VIX/T10Y2Y history on the same business days ending ``end``."""
    idx = pd.bdate_range(end=pd.Timestamp(end), periods=n)
    rng = np.random.RandomState(seed)
    # Two regimes so the fit has something to separate.
    drift = np.where(np.arange(n) % 140 < 90, 0.0008, -0.0012)
    vol = np.where(np.arange(n) % 140 < 90, 0.008, 0.02)
    spy = pd.DataFrame({"Close": 400 * np.exp(np.cumsum(rng.normal(drift, vol)))}, index=idx)
    macro = pd.DataFrame({
        "VIXCLS": 15 + 20 * (vol - 0.008) / 0.012 + rng.normal(0, 1.0, n),
        "T10Y2Y": 0.5 + rng.normal(0, 0.1, n),
    }, index=idx)
    return spy, macro


@pytest.fixture
def hmm_env(disable_historical_store, monkeypatch, tmp_path):
    """Deterministic feature set: only VIXCLS/T10Y2Y, no optional features."""
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(settings, "HMM_REGIME_CALIBRATION_ENABLED", False)
    monkeypatch.setattr(settings, "HMM_CREDIT_SPREAD_FEATURE_ENABLED", False)
    monkeypatch.setattr(settings, "HMM_INFLATION_FEATURE_ENABLED", False)
    monkeypatch.setattr(settings, "HMM_VOL_TERM_SPREAD_FEATURE_ENABLED", False)
    monkeypatch.setattr(settings, "HMM_STANDARDIZE_FEATURES_ENABLED", False)
    return tmp_path


def _run(spy, macro, now_utc, monkeypatch, *, persist=False):
    monkeypatch.setattr(macro_engine, "_utc_now", lambda: now_utc)
    reasons = []
    original = MacroEngine._calibration_unavailable

    def spy_unavailable(self, reason, **kw):
        reasons.append(reason)
        return original(self, reason, **kw)

    monkeypatch.setattr(MacroEngine, "_calibration_unavailable", spy_unavailable)
    out = MacroEngine(data_engine=_StubMacroEngine(macro)).compute_hmm_risk_on_probability(
        spy, persist=persist)
    return out, reasons


def _without_bound(spy, macro, now_utc, monkeypatch):
    """The pre-fix computation: the same call with the age bound switched off."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(macro_engine, "hmm_macro_history_staleness",
                   lambda *a, **k: (False, {}), raising=False)
        out, _ = _run(spy, macro, now_utc, mp)
    return out


# SPY ends Wednesday 2026-11-25; the cycle runs that evening (session closed).
SPY_END = "2026-11-25"
EVENING = _et(2026, 11, 25, 18, 0)


class TestStaleMacroHistory:
    def test_reproduced_case_84_days_stale_is_unavailable(self, hmm_env, monkeypatch):
        spy, macro = _history(SPY_END)
        macro = macro.loc[:"2026-09-02"]  # 84 calendar days before 2026-11-25
        out, reasons = _run(spy, macro, EVENING, monkeypatch)
        assert out is None
        assert reasons == ["macro_history_stale"]

    @pytest.mark.parametrize("n_days", [11, 14, 30, 84])
    def test_truncated_beyond_bound_is_unavailable(self, hmm_env, monkeypatch, n_days):
        spy, macro = _history(SPY_END)
        cutoff = pd.Timestamp(SPY_END) - pd.Timedelta(days=n_days)
        macro = macro.loc[:cutoff]
        last = macro.index[-1]
        age = (pd.Timestamp(SPY_END) - last).days
        out, reasons = _run(spy, macro, EVENING, monkeypatch)
        if age > 10:
            assert out is None and reasons == ["macro_history_stale"]
        else:  # the cutoff fell on a weekend; the last business day is in bound
            assert out is not None

    @pytest.mark.parametrize("n_days", [0, 1, 2, 6, 8])
    def test_within_bound_is_unchanged(self, hmm_env, monkeypatch, n_days):
        spy, macro = _history(SPY_END)
        macro = macro.loc[:pd.Timestamp(SPY_END) - pd.Timedelta(days=n_days)]
        out, reasons = _run(spy, macro, EVENING, monkeypatch)
        assert reasons == []
        assert out is not None and np.isfinite(out["risk_on_probability"])
        assert out == _without_bound(spy, macro, EVENING, monkeypatch)

    def test_boundary_is_age_greater_than_ten_days(self, hmm_env, monkeypatch):
        # Last feature row Friday 2026-11-13; 10 days to Mon 11-23 (in bound),
        # 11 days to Tue 11-24 (stale). Same rule as fred_observation_is_stale.
        spy, macro = _history("2026-11-13")
        ok, reasons = _run(spy, macro, _et(2026, 11, 23, 18, 0), monkeypatch)
        assert ok is not None and reasons == []
        stale, reasons = _run(spy, macro, _et(2026, 11, 24, 18, 0), monkeypatch)
        assert stale is None and reasons == ["macro_history_stale"]


class TestWeekendsAndHolidays:
    def test_monday_morning_with_data_through_friday(self, hmm_env, monkeypatch):
        spy, macro = _history("2026-11-20")  # Friday
        monday = _et(2026, 11, 23, 9, 0)
        out, reasons = _run(spy, macro, monday, monkeypatch)
        assert reasons == []
        assert out is not None
        assert out == _without_bound(spy, macro, monday, monkeypatch)

    def test_monday_morning_with_fred_vix_one_day_behind(self, hmm_env, monkeypatch):
        spy, macro = _history("2026-11-20")
        macro = macro.loc[:"2026-11-19"]  # FRED VIX lags a session
        out, reasons = _run(spy, macro, _et(2026, 11, 23, 9, 0), monkeypatch)
        assert reasons == [] and out is not None

    def test_monday_after_thanksgiving_with_macro_through_wednesday(self, hmm_env, monkeypatch):
        # Thanksgiving 2026-11-26 closed, 11-27 half day; FRED lagging to Wed.
        spy, macro = _history("2026-11-27")
        macro = macro.loc[:"2026-11-25"]
        out, reasons = _run(spy, macro, _et(2026, 11, 30, 9, 0), monkeypatch)
        assert reasons == [] and out is not None


class TestCalibratedPath:
    def _flag_on(self, monkeypatch):
        monkeypatch.setattr(settings, "HMM_REGIME_CALIBRATION_ENABLED", True)
        monkeypatch.setattr(settings, "HMM_ENSEMBLE_SEEDS", [42])
        monkeypatch.setattr(settings, "HMM_ENSEMBLE_WINDOW_DAYS", [504])

    def test_stale_writes_unavailable_sidecar_with_as_of_and_age(self, hmm_env, monkeypatch):
        self._flag_on(monkeypatch)
        spy, macro = _history(SPY_END)
        macro = macro.loc[:"2026-09-02"]
        out, reasons = _run(spy, macro, EVENING, monkeypatch, persist=True)
        assert out is None and reasons == ["macro_history_stale"]
        record = json.loads((hmm_env / SIDECAR).read_text())
        assert record["status"] == "unavailable"
        assert record["reason"] == "macro_history_stale"
        assert record["risk_on_probability"] is None
        assert record["detail"]["features_as_of"] == "2026-09-02"
        assert record["detail"]["features_age_days"] == 84
        assert record["detail"]["max_age_days"] == 10
        assert record["detail"]["today_et"] == "2026-11-25"

    def test_partial_drop_can_push_the_last_row_past_the_bound(self, hmm_env, monkeypatch):
        # Calibrated path reads the frame AFTER the partial-session drop: with
        # data through today's still-open session and the previous row 11+
        # days back, the frame the fit reads is stale.
        self._flag_on(monkeypatch)
        spy, macro = _history("2026-11-12")
        today = pd.Timestamp("2026-11-25")
        spy = pd.concat([spy, pd.DataFrame({"Close": [spy["Close"].iloc[-1]]}, index=[today])])
        macro = pd.concat([macro, pd.DataFrame({"VIXCLS": [16.0], "T10Y2Y": [0.5]}, index=[today])])
        out, reasons = _run(spy, macro, _et(2026, 11, 25, 11, 0), monkeypatch)
        assert out is None and reasons == ["macro_history_stale"]

    def test_fresh_calibrated_reading_is_unchanged(self, hmm_env, monkeypatch):
        self._flag_on(monkeypatch)
        spy, macro = _history(SPY_END)
        out, reasons = _run(spy, macro, EVENING, monkeypatch)
        assert reasons == []
        assert out is not None and "calibration" in out
        assert out["calibrated_as_of"] == SPY_END
        expected = _without_bound(spy, macro, EVENING, monkeypatch)
        assert json.dumps(out, sort_keys=True, default=str) == json.dumps(
            expected, sort_keys=True, default=str)


class TestStalenessHelper:
    def _frame(self, last: str) -> pd.DataFrame:
        return pd.DataFrame({"x": [1.0, 2.0]}, index=pd.to_datetime(["2026-01-02", last]))

    def test_bound_is_the_max_over_bounded_series(self):
        from macro_engine import hmm_macro_history_staleness

        stale, detail = hmm_macro_history_staleness(
            self._frame("2026-11-20"), ["VIXCLS", "T10Y2Y", "BAA10Y", "T10YIE"],
            _et(2026, 11, 23, 9, 0))
        assert not stale
        assert detail["max_age_days"] == 10
        assert detail["bound_series"] == ["VIXCLS", "T10Y2Y"]
        assert detail["features_age_days"] == 3

    def test_et_session_date_not_utc_date(self):
        # 21:00 ET Monday is Tuesday in UTC; the age is counted to Monday.
        from macro_engine import hmm_macro_history_staleness

        _, detail = hmm_macro_history_staleness(
            self._frame("2026-11-13"), ["VIXCLS"], _et(2026, 11, 23, 21, 0))
        assert detail["today_et"] == "2026-11-23" and detail["features_age_days"] == 10

    def test_undatable_last_row_is_stale(self):
        from macro_engine import hmm_macro_history_staleness

        frame = pd.DataFrame({"x": [1.0, 2.0]}, index=["a", "b"])
        stale, _ = hmm_macro_history_staleness(frame, ["VIXCLS"], _et(2026, 11, 23, 9, 0))
        assert stale

    def test_empty_frame_is_stale(self):
        from macro_engine import hmm_macro_history_staleness

        stale, _ = hmm_macro_history_staleness(
            pd.DataFrame({"x": []}), ["VIXCLS"], _et(2026, 11, 23, 9, 0))
        assert stale


class TestDownstreamOfStaleHmm:
    """What a stale-macro (now unavailable) HMM does to each consumer.

    None of these consumers changed in this PR; the test pins that the
    unavailable reading takes each one's existing fail-closed or skip branch
    with no NaN size and no exception.
    """

    @pytest.fixture
    def stale_macro_dto(self, hmm_env, monkeypatch):
        from dto_models import MacroEconomicDTO

        spy, macro = _history(SPY_END)
        out, reasons = _run(spy, macro.loc[:"2026-09-02"], EVENING, monkeypatch)
        assert out is None and reasons == ["macro_history_stale"]
        # As production_steps.py / advisory_inputs.py build it from a None result.
        return MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.0, inflation_rate=2.0,
                                hmm_risk_on_probability=None, hmm_regime_state=None)

    def test_regime_multiplier_unmeasured_and_new_entry_sized_zero(self, stale_macro_dto):
        from datetime import datetime as _dt

        from dto_models import FundamentalDataDTO, MarketBarDTO
        from signals.base import SignalContext
        from signals.regime_multiplier import RegimeMultiplierSignal
        from sizing.position_sizer import size_position

        bar = MarketBarDTO(_dt.now(), "TEST", 100.0, 100.0, 100.0, 100.0, 1000)
        fund = FundamentalDataDTO(ticker="TEST", pe_ratio=None, pb_ratio=None, dividend_yield=0.0,
                                  book_value=0.0, eps_trailing=0.0, dividend_growth_rate=0.0,
                                  payout_ratio=0.0, sector="Unknown", company_name="Unknown")
        sig = RegimeMultiplierSignal().compute(
            pd.Series(dtype=float), SignalContext(bar=bar, fundamentals=fund, macro=stale_macro_dto))
        assert np.isnan(sig.confidence)
        decision = size_position(0.05, regime_multiplier=sig.confidence,
                                 meta_label_composite=1.0, max_position_weight=0.10)
        assert decision.final_weight == 0.0
        assert decision.unmeasured_inputs

    def test_risk_gate_hmm_check_skips(self, stale_macro_dto):
        from execution.broker_base import OrderIntent, OrderSide, OrderType
        from execution.risk_gate import PreTradeRiskGate, RiskContext

        intent = OrderIntent(strategy_id="test", symbol="AAPL", side=OrderSide.BUY, qty=1.0,
                             order_type=OrderType.MARKET)
        res = PreTradeRiskGate().hmm_regime_check(intent, RiskContext(macro=stale_macro_dto))
        assert res.passed and "unavailable" in res.reason

    def test_robinhood_preflight_vetoes_buys(self, stale_macro_dto):
        import execution.agentic_preflight as ap

        reading = ap.RegimeNow(stale_macro_dto.hmm_risk_on_probability, stale_macro_dto.market_regime)
        assert ap.regime_level_reasons(reading, 0.8) == [ap.REGIME_UNAVAILABLE]

    def test_paper_probe_withheld_not_nan(self, stale_macro_dto):
        from main_orchestrator import _probe_weight_for_row

        row = {"Symbol": "XYZ", "Regime_Multiplier": float("nan"),
               "Meta_Label_Composite": 1.0, "GARCH_Vol": 0.3}
        weight, reason = _probe_weight_for_row(row, 0.02)
        assert weight == 0.0 and reason == "regime_multiplier_not_positive"
