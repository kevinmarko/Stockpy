"""
tests/test_strategy_engine.py
=============================
Owning end-to-end suite for ``strategy_engine.py`` (the core trade-signal
generator). Fills the surfaces that had only indirect coverage from other
files, WITHOUT duplicating them.

Coverage:
  1. TestEvaluateSecurityContract  — the full ``evaluate_security()`` return-dict
     contract (all documented keys + types; buyRange AND sellRange present;
     Score_Components weighted & finite; Symbol/Price echo the bar).
  2. TestSizingWiring              — the Kelly-Target sizing pipeline inside
     evaluate_security: the HMM ``regime_multiplier`` and ``meta_label_composite``
     actually SCALE the sizing (Post = clamp(Pre * regime * meta)); neutral
     multiplier when the HMM is absent; the final clamp to
     ``settings.MAX_POSITION_WEIGHT``.
  3. TestKillSwitchOverlay         — the hard BUY/STRONG BUY -> HOLD override that
     fires when ``macro.killSwitch`` is active (differential test).
  4. TestApplyTacticalRanges       — the pure ``apply_tactical_ranges`` helper's
     buy/hold/reduce branches, Graham cap, support>resistance fallback, stop clamp.
  5. TestGenerateRobinhoodAdvice   — the ``_generate_robinhood_advice`` helper's
     no-position / accumulate / maintain / trim branches and break-even adjustment.
  6. TestNoOptionsOverlay          — the text-only options overlay is gone
     (no "Option Strategy" key since step 4f, no "OPTIONS HEDGE" note).

Files checked to AVOID duplication (their surfaces are deliberately not re-tested here):
  - tests/test_sell_side_range.py       (owns apply_sell_side_range + sellRange schema)
  - tests/test_kelly_no_history.py      (owns _calculate_kelly_sizing vol-target fallback + clamp math)
  - tests/test_kelly_per_strategy.py    (owns per-strategy bootstrap Kelly + path tags)
  - tests/test_regime_multiplier.py     (owns the RegimeMultiplierSignal module in isolation)
  - tests/test_quantitative_models.py   (owns action-signal thresholds, buyRange strings, Kelly values)
  - tests/test_signal_parity.py         (owns refactor-vs-legacy score/action parity)

All tests are fully OFFLINE (every input is supplied; no network). An in-memory
``TransactionsStore`` is injected everywhere per this repo's documented DI pattern
so sizing never depends on the on-disk DB.
"""
from __future__ import annotations

import math
import re
from datetime import datetime

import pytest

from settings import settings
from dto_models import (
    MarketBarDTO,
    FundamentalDataDTO,
    MacroEconomicDTO,
    RobinhoodPositionDTO,
    ExecutionRangeParameters,
)
from strategy_engine import StrategyEngine, apply_tactical_ranges
from transactions_store import TransactionsStore


# ---------------------------------------------------------------------------
# Determinism fixtures (repo conventions)
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _pin_signal_weights(monkeypatch):
    """Pin SIGNAL_WEIGHTS to the declared defaults so action-signal assertions are
    stable regardless of whatever the local ``.env`` in this checkout has tuned
    (operator-customized weights via the Strategy Matrix tab are a legitimate
    deployment state). Mirrors the fix in tests/test_signal_parity.py and
    tests/test_quantitative_models.py's parity counterparts.
    """
    monkeypatch.setattr(
        settings, "SIGNAL_WEIGHTS", type(settings)(_env_file=None).SIGNAL_WEIGHTS
    )


@pytest.fixture(autouse=True)
def _auto_disable_historical_store(disable_historical_store):
    """Keep any DB-backed engine path off the on-disk store (harmless for the pure
    strategy engine, but matches the repo-wide 'HISTORICAL_STORE_ENABLED trap' guard)."""
    yield


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------
def _engine() -> StrategyEngine:
    """StrategyEngine with an injected in-memory transactions store (empty -> the
    vol-target sizing fallback path, which is deterministic for a given garch_vol)."""
    return StrategyEngine(transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))


def _engine_warm_vol_target() -> StrategyEngine:
    """StrategyEngine whose store is warmed to the WS3 scale-in ceiling.

    Seeds 30 all-winning closed trades: the aggregate payoff ratio b is
    undefined (no losses) so sizing still takes the vol-target fallback, but with
    n_trades=30 the WS3 cold-start scale-in factor is exactly 1.0 -- i.e. the
    pre-regime weight equals the UN-scaled vol-target weight. Used by the sizing-
    wiring tests, whose assertions verify the regime-multiplier/clamp arithmetic
    layered on top of a full (un-ramped) vol-target weight."""
    store = TransactionsStore(db_url="sqlite:///:memory:")
    ts = datetime.now()
    for _i in range(30):
        _tid = store.record_trade(
            symbol="SEED", side="long", entry_ts=ts, entry_price=100.0, shares=1.0,
            strategy="main_pipeline",  # the aggregate path counts model trades only
        )
        store.close_trade(_tid, exit_ts=ts, exit_price=110.0)
    return StrategyEngine(transactions_store=store)


def _bar(ticker: str = "JNJ", close: float = 157.50) -> MarketBarDTO:
    # High/low chosen wide enough that the DTO does not clamp open/close.
    return MarketBarDTO(datetime.now(), ticker, close - 2.5, close + 0.5, close - 3.0, close, 4_500_000)


def _fund(sector: str = "Healthcare") -> FundamentalDataDTO:
    return FundamentalDataDTO(
        ticker="JNJ", company_name="Johnson & Johnson", sector=sector,
        pe_ratio=16.5, pb_ratio=1.45, book_value=110.00, eps_trailing=9.50,
        dividend_yield=0.0310, dividend_growth_rate=0.065, payout_ratio=0.52,
    )


def _macro_riskon(vix: float = 15.0, hmm=None) -> MacroEconomicDTO:
    # Low credit spread + non-inverted curve => RISK ON. VIX/hmm are the knobs
    # the sizing/killSwitch tests turn without disturbing the base regime.
    return MacroEconomicDTO(
        yield_curve_10y_2y=0.45, high_yield_oas=2.50, inflation_rate=2.10,
        nominal_10y=4.0, vix_value=vix, hmm_risk_on_probability=hmm,
    )


# Regexes locking in the tactical-range string contracts.
_BUY_ZONE_RE = re.compile(r"^Buy Zone: \$([0-9]+\.[0-9]{2}) - \$([0-9]+\.[0-9]{2})$")
_HOLD_RANGE_RE = re.compile(r"^Hold Range: \$([0-9]+\.[0-9]{2}) - \$([0-9]+\.[0-9]{2})$")
_TRIM_RE = re.compile(r"^Trim @ \$([0-9]+\.[0-9]{2}) \| Stop @ \$([0-9]+\.[0-9]{2})$")


# ===========================================================================
# 1. evaluate_security full return contract
# ===========================================================================
class TestEvaluateSecurityContract:
    """Pins the complete public shape of evaluate_security()'s return dict."""

    _EXPECTED_KEYS = {
        "Symbol", "Price", "Action Signal", "Advice", "Actionable Advice Signal",
        "Score", "Kelly Target", "Score_Components", "Meta_Label_Composite",
        "Regime_Multiplier", "Kelly_Target_Pre_Regime", "Kelly_Target_Post_Regime",
        "GARCH_Vol", "buyRange", "sellRange",
        "Robinhood Shares", "Robinhood Avg Cost", "Robinhood Dividends",
        "Robinhood Advice", "Strategy Explainer Notes",
    }

    def _run(self):
        return _engine().evaluate_security(
            bar=_bar(), fundamentals=_fund(), macro=_macro_riskon(),
            forecast_price=168.00, trend_strength=72.0, atr=2.50, garch_vol=0.20,
        )

    def test_returns_full_key_set(self):
        out = self._run()
        assert self._EXPECTED_KEYS.issubset(out.keys()), (
            f"missing keys: {self._EXPECTED_KEYS - set(out.keys())}"
        )

    def test_core_field_types(self):
        out = self._run()
        assert isinstance(out["Symbol"], str) and out["Symbol"] == "JNJ"
        assert isinstance(out["Action Signal"], str)
        assert isinstance(out["Score"], int)
        assert isinstance(out["Kelly Target"], float)
        assert isinstance(out["Score_Components"], dict)
        assert isinstance(out["Strategy Explainer Notes"], str)

    def test_buy_and_sell_ranges_present_and_nonempty(self):
        out = self._run()
        assert isinstance(out["buyRange"], str) and out["buyRange"]
        assert isinstance(out["sellRange"], str) and out["sellRange"]

    def test_price_echoes_bar_close(self):
        out = self._run()
        assert out["Price"] == pytest.approx(157.50)

    def test_score_components_are_finite_floats(self):
        out = self._run()
        comps = out["Score_Components"]
        assert all(isinstance(v, float) and math.isfinite(v) for v in comps.values())

    def test_action_signal_is_a_known_bucket(self):
        out = self._run()
        assert out["Action Signal"] in {"STRONG BUY", "BUY", "HOLD", "RISK REDUCE"}


# ===========================================================================
# 1b. Forecast Backfill Meta-Labeler Bridge feature widening: the 9 new
#     ``row`` keys (roc_6m/ROC_6M, Vol_20, Vol_50, Vol_Ratio, RSI_14, MACD,
#     MACD_Signal, ROC_5, ROC_20) reach the aggregator's ``row`` argument at
#     the values the caller supplied -- including the alias keys that reuse
#     existing params (RSI_14==rsi, MACD==macd_line, MACD_Signal==macd_signal).
#     See ml/meta_bootstrap.py::LIVE_ROW_FEATURE_WHITELIST (a concurrent
#     agent widens that whitelist to match these exact key names).
# ===========================================================================
class TestBridgeFeatureWideningRow:
    """Captures the internal ``row`` Series via a monkeypatched
    ``SignalAggregator.aggregate`` rather than asserting on
    ``evaluate_security()``'s return dict -- these features feed the
    aggregator/meta-labeler contract, not scoring output, so the return
    dict has no surface for them.
    """

    def test_new_bridge_features_present_in_row(self, monkeypatch):
        captured: dict = {}

        def _fake_aggregate(self_agg, row, context):
            captured["row"] = row
            # Real 6-tuple contract: (final_score, score_log, warnings,
            # details, outputs, meta_label_composite).
            return 50.0, [], [], [], {}, 1.0

        monkeypatch.setattr(
            "signals.aggregator.SignalAggregator.aggregate", _fake_aggregate
        )

        _engine().evaluate_security(
            bar=_bar(), fundamentals=_fund(), macro=_macro_riskon(),
            forecast_price=168.00, trend_strength=72.0, atr=2.50,
            macd_line=1.11, macd_signal=0.98, rsi=63.5,
            garch_vol=0.20,
            roc_6m=1.23, vol_20=4.56, vol_50=7.89, vol_ratio=0.5,
            roc_5=0.01, roc_20=0.02,
        )

        row = captured["row"]
        assert row["roc_6m"] == pytest.approx(1.23)
        assert row["ROC_6M"] == pytest.approx(1.23)
        assert row["Vol_20"] == pytest.approx(4.56)
        assert row["Vol_50"] == pytest.approx(7.89)
        assert row["Vol_Ratio"] == pytest.approx(0.5)
        assert row["ROC_5"] == pytest.approx(0.01)
        assert row["ROC_20"] == pytest.approx(0.02)
        assert row["RSI_14"] == row["rsi"] == pytest.approx(63.5)
        assert row["MACD"] == row["macd_line"] == pytest.approx(1.11)
        assert row["MACD_Signal"] == row["macd_signal"] == pytest.approx(0.98)

    def test_features_a_caller_omits_are_missing_not_zero(self, monkeypatch):
        """A feature the caller never passes was not measured: NaN / None, never
        a 0.0 or 50.0 a meta-labeler would read as a real value (2026-12)."""
        captured: dict = {}

        def _fake_aggregate(self_agg, row, context):
            captured["row"] = row
            return 50.0, [], [], [], {}, 1.0

        monkeypatch.setattr(
            "signals.aggregator.SignalAggregator.aggregate", _fake_aggregate
        )

        _engine().evaluate_security(
            bar=_bar(), fundamentals=_fund(), macro=_macro_riskon(),
            forecast_price=168.00, trend_strength=72.0, atr=2.50, garch_vol=0.20,
        )

        row = captured["row"]
        for name in ("roc_6m", "ROC_6M", "ROC_12M", "ROC_5", "ROC_20", "SMA_200", "RSI_2"):
            assert row[name] != row[name], name  # NaN
        for name in ("Vol_20", "Vol_50", "Vol_Ratio"):
            assert row[name] is None, name


# ===========================================================================
# 2. Sizing wiring: regime multiplier + meta composite + clamp
# ===========================================================================
class TestSizingWiring:
    """The Kelly Target pipeline: Pre -> * regime_multiplier * meta_composite -> clamp."""

    @pytest.fixture(autouse=True)
    def _neutralize_meta_registry(self):
        """Order-independence guard: the global singleton
        ``ml.meta_labeling.global_meta_registry`` persists across test files, and
        other suites (e.g. tests/test_main_orchestrator.py's full-pipeline run)
        may register a real MetaLabeler into it. A stray labeler makes
        ``SignalAggregator`` apply the meta hard-gate and force
        ``meta_label_composite`` to 0.0, zeroing Kelly Target and breaking these
        tests' ``Post = Pre * regime * meta`` arithmetic. Snapshot the registry's
        backing dict, clear it so ``meta_label_composite`` stays neutral (1.0),
        then restore the exact prior state afterwards (never leaking OUR change
        either). The registry exposes no ``clear()``; mutate ``_labelers`` in
        place so the singleton identity the aggregator imported is preserved.
        """
        from ml.meta_labeling import global_meta_registry

        snapshot = dict(global_meta_registry._labelers)
        global_meta_registry._labelers.clear()
        try:
            yield
        finally:
            global_meta_registry._labelers.clear()
            global_meta_registry._labelers.update(snapshot)

    def _run(self, *, garch_vol=0.80, hmm=None):
        # Warm store (WS3 scale-in factor 1.0) so the pre-regime weight is the
        # full un-ramped vol-target weight these wiring assertions expect.
        return _engine_warm_vol_target().evaluate_security(
            bar=_bar(), fundamentals=_fund(), macro=_macro_riskon(hmm=hmm),
            forecast_price=168.00, trend_strength=72.0, atr=2.50, garch_vol=garch_vol,
        )

    def test_vol_target_fallback_sets_pre_regime_weight(self):
        """Warm store (scale-in 1.0) + garch_vol=0.80 -> vol-target fallback = 0.10/0.80 = 0.125
        (Pre-regime), below KELLY_CAP (0.20) so the cap does not bind."""
        out = self._run(garch_vol=0.80, hmm=None)
        assert out["Kelly_Target_Pre_Regime"] == pytest.approx(0.125, rel=1e-6)

    def test_low_vol_fallback_is_capped_at_kelly_cap(self):
        """2026-11-23: garch_vol=0.20 -> vol-target 0.5, capped at KELLY_CAP (0.20)
        on the cold-start fallback. The telemetry names it, but it is not a
        was_capped event (it would trip cap escalation and alerts every cycle)."""
        out = self._run(garch_vol=0.20, hmm=1.0)
        assert out["Kelly_Target_Pre_Regime"] == pytest.approx(settings.KELLY_CAP, rel=1e-9)
        assert out["Sizing_Binding_Constraint"] == "cold_start_kelly_cap"
        assert out["Sizing_Was_Capped"] is False

    def test_unmeasured_multiplier_when_hmm_absent_sizes_new_entry_at_zero(self):
        # Operator decision (2026-11): a missing HMM opinion is unmeasured
        # (NaN), and size_position() sizes the new entry at 0. It used to be
        # a neutral 1.0 (Post == Pre, full size).
        out = self._run(garch_vol=0.80, hmm=None)
        assert math.isnan(out["Regime_Multiplier"])
        assert out["Kelly_Target_Pre_Regime"] == pytest.approx(0.125, rel=1e-6)
        assert out["Kelly_Target_Post_Regime"] == 0.0
        assert out["Kelly Target"] == 0.0
        # Not a hard-ceiling cap event.
        assert out["Sizing_Was_Capped"] is False

    def test_regime_multiplier_scales_kelly_target(self):
        """hmm_risk_on_probability=0.5 -> Regime_Multiplier==0.5, Post = Pre * 0.5."""
        out = self._run(garch_vol=0.80, hmm=0.5)
        assert out["Regime_Multiplier"] == pytest.approx(0.5, rel=1e-6)
        assert out["Kelly_Target_Pre_Regime"] == pytest.approx(0.125, rel=1e-6)
        assert out["Kelly_Target_Post_Regime"] == pytest.approx(0.0625, rel=1e-6)
        # Kelly Target is the post-regime figure.
        assert out["Kelly Target"] == pytest.approx(out["Kelly_Target_Post_Regime"])

    def test_meta_composite_is_neutral_and_wired(self):
        """Default registry has no MetaLabelers -> composite is exactly 1.0, and the
        Post value equals the clamped product of BOTH multipliers (identity check)."""
        out = self._run(garch_vol=0.20, hmm=0.5)
        meta = out["Meta_Label_Composite"]
        assert meta == pytest.approx(1.0)
        expected = max(
            0.0,
            min(
                out["Kelly_Target_Pre_Regime"] * out["Regime_Multiplier"] * meta,
                settings.MAX_POSITION_WEIGHT,
            ),
        )
        assert out["Kelly_Target_Post_Regime"] == pytest.approx(expected, rel=1e-9)

    def test_kelly_target_clamped_to_max_position_weight(self):
        """garch_vol=0.01 -> vol-target 0.10/0.01=10 capped at MAX_LEVERAGE(2.0), then
        at KELLY_CAP (2026-11-23); a MAX_POSITION_WEIGHT below KELLY_CAP clamps it
        further inside _calculate_kelly_sizing (never 2.0). hmm=1.0 (a measured,
        neutral regime opinion; a missing one would size the entry at 0)."""
        out = self._run(garch_vol=0.01, hmm=1.0)
        assert out["Kelly_Target_Pre_Regime"] == pytest.approx(
            min(settings.KELLY_CAP, settings.MAX_POSITION_WEIGHT)
        )
        assert out["Kelly Target"] == pytest.approx(min(settings.KELLY_CAP, settings.MAX_POSITION_WEIGHT))
        assert out["Kelly Target"] <= settings.MAX_POSITION_WEIGHT + 1e-12

    def test_kelly_target_never_negative(self, monkeypatch):
        # "block" mode keeps the raw HMM multiplier (size_down would floor it
        # at HMM_BEAR_MIN_SIZE_MULTIPLIER; tests/test_bear_regime_size_down.py).
        from settings import settings as _s
        monkeypatch.setattr(_s, "HMM_REGIME_GATE_MODE", "block")
        out = self._run(garch_vol=0.20, hmm=0.0)  # multiplier 0.0 -> Post 0.0
        assert out["Kelly Target"] >= 0.0
        assert out["Kelly_Target_Post_Regime"] == pytest.approx(0.0)

    def test_etf_transmission_multiplier_kwarg_is_gone(self):
        """The ETF derate kwarg was removed in the 2026-09 settings/schema trim
        (step 4f); a stale caller must fail loudly rather than be ignored."""
        with pytest.raises(TypeError):
            _engine_warm_vol_target().evaluate_security(
                bar=_bar(), fundamentals=_fund(), macro=_macro_riskon(hmm=None),
                forecast_price=168.00, trend_strength=72.0, atr=2.50,
                garch_vol=0.20, etf_transmission_multiplier=1.0,
            )


# ===========================================================================
# 3. killSwitch hard overlay override
# ===========================================================================
class TestKillSwitchOverlay:
    """macro.killSwitch forces STRONG BUY/BUY -> HOLD inside evaluate_security."""

    def _run(self, macro):
        return _engine().evaluate_security(
            bar=_bar(), fundamentals=_fund(), macro=macro,
            forecast_price=168.00, trend_strength=72.0, atr=2.50, garch_vol=0.20,
        )

    def test_killswitch_forces_bullish_to_hold(self):
        # Baseline: benign macro on the bullish setup yields an accumulate signal.
        benign = self._run(_macro_riskon(vix=15.0))
        assert benign["Action Signal"] in {"BUY", "STRONG BUY"}, (
            f"baseline should be bullish, got {benign['Action Signal']!r}"
        )
        # Same inputs, VIX=35 -> killSwitch True (vix>30) -> forced HOLD.
        killed = self._run(_macro_riskon(vix=35.0))
        assert killed["Action Signal"] == "HOLD"
        assert "Systemic Risk Overlay" in killed["Advice"]

    def test_pre_macro_action_keeps_the_buy_the_kill_switch_held(self):
        """Action_Signal_Pre_Macro (paper-only measurement) is the action before
        the override; "Action Signal" (advisory + Robinhood queue) still HOLDs."""
        benign = self._run(_macro_riskon(vix=15.0))
        killed = self._run(_macro_riskon(vix=35.0))
        assert benign["Action_Signal_Pre_Macro"] == benign["Action Signal"]
        assert killed["Action Signal"] == "HOLD"
        assert killed["Action_Signal_Pre_Macro"] == benign["Action Signal"]
        assert killed["Action_Signal_Pre_Macro"] in {"BUY", "STRONG BUY"}

    def test_sizing_path_is_the_tag_head_and_log_only(self):
        """Sizing_Path (rule study S6, operator answer 5): the sizing path tag up
        to its first "(", or None; it never changes the Kelly Target."""
        from strategy_engine import _sizing_path

        out = self._run(_macro_riskon(vix=15.0))
        assert isinstance(out["Sizing_Path"], str) and "(" not in out["Sizing_Path"] and out["Sizing_Path"]
        assert _sizing_path("vol_target_postcut_ramp(scalein=0.50,n=12)") == "vol_target_postcut_ramp"
        assert _sizing_path("aggregate_kelly_5th_pct(n=40,k5=0.01,k50=0.02)") == "aggregate_kelly_5th_pct"
        assert _sizing_path("cold_start_no_vol") == "cold_start_no_vol"
        for bad in (None, "", "  ", 3.0):
            assert _sizing_path(bad) is None

    def test_killswitch_property_actually_active(self):
        """Sanity: the macro used above truly has killSwitch True (vix>30)."""
        assert _macro_riskon(vix=35.0).killSwitch is True
        assert _macro_riskon(vix=15.0).killSwitch is False


# ===========================================================================
# 4. apply_tactical_ranges (pure helper)
# ===========================================================================
class TestApplyTacticalRanges:
    def test_buy_zone_branch(self):
        params = ExecutionRangeParameters(current_price=100.00, safe_atr=2.00, chandelier_long=95.00, chandelier_short=110.00, graham_val=0.0)
        out = apply_tactical_ranges("BUY", params)
        m = _BUY_ZONE_RE.match(out)
        assert m is not None, f"unexpected: {out!r}"
        support, resistance = map(float, m.groups())
        assert support == pytest.approx(100.00 - 1.5 * 2.00)   # 97.00
        assert resistance == pytest.approx(100.00 - 0.5 * 2.00)  # 99.00
        assert support < resistance

    def test_strong_buy_uses_same_buy_zone_branch(self):
        params = ExecutionRangeParameters(current_price=50.00, safe_atr=1.00, chandelier_long=48.00, chandelier_short=55.00)
        out = apply_tactical_ranges("STRONG BUY", params)
        assert _BUY_ZONE_RE.match(out), f"STRONG BUY should share the Buy Zone branch: {out!r}"

    def test_graham_number_caps_resistance(self):
        # graham_val (98.20) < computed resistance (99.00) -> resistance clamped to graham.
        params = ExecutionRangeParameters(current_price=100.00, safe_atr=2.00, chandelier_long=95.00, chandelier_short=110.00, graham_val=98.20)
        out = apply_tactical_ranges("BUY", params)
        _, resistance = map(float, _BUY_ZONE_RE.match(out).groups())
        assert resistance == pytest.approx(98.20)

    def test_support_above_resistance_falls_back(self):
        # A large graham cap can drag resistance below support -> fallback S=price*0.95, R=price.
        params = ExecutionRangeParameters(current_price=100.00, safe_atr=2.00, chandelier_long=95.00, chandelier_short=110.00, graham_val=90.00)
        out = apply_tactical_ranges("BUY", params)
        support, resistance = map(float, _BUY_ZONE_RE.match(out).groups())
        assert support == pytest.approx(95.00)   # 100 * 0.95
        assert resistance == pytest.approx(100.00)

    def test_hold_range_uses_chandelier_when_available(self):
        params = ExecutionRangeParameters(current_price=100.00, safe_atr=2.00, chandelier_long=96.00, chandelier_short=0.0)
        out = apply_tactical_ranges("HOLD", params)
        support, resistance = map(float, _HOLD_RANGE_RE.match(out).groups())
        assert support == pytest.approx(96.00)          # chandelier_long
        assert resistance == pytest.approx(104.00)      # price + 2*ATR

    def test_hold_range_falls_back_to_atr_support(self):
        params = ExecutionRangeParameters(current_price=100.00, safe_atr=2.00, chandelier_long=0.0, chandelier_short=0.0)
        out = apply_tactical_ranges("HOLD", params)
        support, resistance = map(float, _HOLD_RANGE_RE.match(out).groups())
        assert support == pytest.approx(96.00)          # price - 2*ATR
        assert resistance == pytest.approx(104.00)

    def test_risk_reduce_branch(self):
        params = ExecutionRangeParameters(current_price=100.00, safe_atr=2.00, chandelier_long=94.00, chandelier_short=0.0)
        out = apply_tactical_ranges("RISK REDUCE", params)
        trim, stop = map(float, _TRIM_RE.match(out).groups())
        assert trim == pytest.approx(100.00 + 0.5 * 2.00)  # 101.00
        assert stop == pytest.approx(94.00)                # chandelier_long

    def test_risk_reduce_stop_falls_back_to_atr(self):
        params = ExecutionRangeParameters(current_price=100.00, safe_atr=2.00, chandelier_long=0.0, chandelier_short=0.0)
        out = apply_tactical_ranges("RISK REDUCE", params)
        _, stop = map(float, _TRIM_RE.match(out).groups())
        assert stop == pytest.approx(100.00 - 1.0 * 2.00)  # 98.00

    def test_risk_reduce_stop_clamped_to_floor(self):
        # Pathological ATR would drive the stop negative -> clamp to >= $0.01.
        params = ExecutionRangeParameters(current_price=1.00, safe_atr=10.00, chandelier_long=0.0, chandelier_short=0.0)
        out = apply_tactical_ranges("RISK REDUCE", params)
        _, stop = map(float, _TRIM_RE.match(out).groups())
        assert stop >= 0.01

    def test_risk_reduce_stale_chandelier_above_price_clamped_to_price(self):
        # Finding 9: a stale chandelier_long sitting ABOVE current_price is
        # not a sane hard stop -- clamp to current_price.
        params = ExecutionRangeParameters(current_price=100.00, safe_atr=2.00, chandelier_long=150.00, chandelier_short=0.0)
        out = apply_tactical_ranges("RISK REDUCE", params)
        _, stop = map(float, _TRIM_RE.match(out).groups())
        assert stop == pytest.approx(100.00)

    def test_buy_zone_negative_support_falls_back(self):
        # Finding 13: a large ATR relative to current_price drives support
        # (and even resistance) negative WITHOUT tripping the pre-existing
        # support > resistance guard (both are negative but support < resistance
        # numerically) -- must still fall back to the sane S=price*0.95, R=price pair.
        params = ExecutionRangeParameters(current_price=5.00, safe_atr=12.00, chandelier_long=0.0, chandelier_short=0.0)
        out = apply_tactical_ranges("BUY", params)
        support, resistance = map(float, _BUY_ZONE_RE.match(out).groups())
        assert support >= 0.0
        assert support == pytest.approx(5.00 * 0.95)
        assert resistance == pytest.approx(5.00)

    def test_hold_range_negative_support_falls_back(self):
        # Finding 14: same floor treatment applied to the HOLD branch's support.
        params = ExecutionRangeParameters(current_price=5.00, safe_atr=4.00, chandelier_long=0.0, chandelier_short=0.0)
        out = apply_tactical_ranges("HOLD", params)
        support, resistance = map(float, _HOLD_RANGE_RE.match(out).groups())
        assert support >= 0.0
        assert support == pytest.approx(5.00 * 0.95)
        assert resistance == pytest.approx(5.00 + 2 * 4.00)


# ===========================================================================
# 5. _generate_robinhood_advice (holding-aware helper)
# ===========================================================================
class TestGenerateRobinhoodAdvice:
    def _pos(self, shares=10.0, avg=100.0, divs=50.0) -> RobinhoodPositionDTO:
        return RobinhoodPositionDTO("JNJ", shares=shares, average_cost=avg, total_dividends=divs)

    def test_no_position_defers_to_system_signal(self):
        eng = _engine()
        out = eng._generate_robinhood_advice("STRONG BUY", 104.5, self._pos(shares=0.0))
        assert "No current position" in out

    def test_buy_signal_recommends_accumulate(self):
        eng = _engine()
        # break-even = 100 - (50/10) = 95; price 104.5 -> +10%.
        out = eng._generate_robinhood_advice("BUY", 104.5, self._pos())
        assert "Accumulate more" in out
        assert "%" in out

    def test_strong_buy_also_accumulates(self):
        eng = _engine()
        out = eng._generate_robinhood_advice("STRONG BUY", 104.5, self._pos())
        assert "Accumulate more" in out

    def test_hold_signal_maintains_and_cites_shares(self):
        eng = _engine()
        out = eng._generate_robinhood_advice("HOLD", 104.5, self._pos(shares=10.0))
        assert "Maintain existing" in out
        assert "10" in out  # share count surfaced

    def test_risk_reduce_recommends_trimming(self):
        eng = _engine()
        out = eng._generate_robinhood_advice("RISK REDUCE", 104.5, self._pos())
        assert "trimming" in out.lower()

    @pytest.mark.parametrize(
        "signal,expected",
        [("BUY", "Current position down 12.00%"), ("HOLD", "Down 12.00%"),
         ("RISK REDUCE", "at a loss of 12.00%")],
    )
    def test_losing_position_reads_as_a_loss(self, signal, expected):
        """A position 12% under break-even read "up -12.00%" / "lock in -12.00%"."""
        eng = _engine()
        out = eng._generate_robinhood_advice(signal, 88.0, self._pos(divs=0.0))
        assert expected in out
        assert "-12.00%" not in out and "lock in" not in out

    def test_gain_wording_is_unchanged(self):
        eng = _engine()
        assert "Current position up 10.00%" in eng._generate_robinhood_advice("BUY", 110.0, self._pos(divs=0.0))
        assert "to lock in 10.00%" in eng._generate_robinhood_advice("RISK REDUCE", 110.0, self._pos(divs=0.0))

    @pytest.mark.parametrize(
        "signal,expected",
        [("BUY", "Accumulate more"), ("HOLD", "Maintain existing"), ("RISK REDUCE", "trimming")],
    )
    def test_cost_fully_paid_back_states_no_percentage(self, signal, expected):
        """Dividends of $1,000 on a $1,000 cost: break-even is 0, so no percentage
        exists. A made-up "0.00%" was printed (CONSTRAINT #4)."""
        eng = _engine()
        out = eng._generate_robinhood_advice(signal, 104.5, self._pos(divs=1000.0))
        assert expected in out
        assert "can't be measured" in out
        assert "%" not in out

    def test_break_even_uses_dividend_adjusted_cost(self):
        eng = _engine()
        # With divs=0 -> break-even 100 -> price 100 is flat (~0.00%); with divs=50 -> break-even
        # 95 -> price 100 is +5.26%. The two must differ, proving the dividend adjustment applies.
        flat = eng._generate_robinhood_advice("BUY", 100.0, self._pos(divs=0.0))
        adj = eng._generate_robinhood_advice("BUY", 100.0, self._pos(divs=50.0))
        assert flat != adj

    @pytest.mark.parametrize(
        "signal,expected",
        [("BUY", "Accumulate more"), ("STRONG BUY", "Accumulate more"),
         ("HOLD", "Maintain existing"), ("RISK REDUCE", "trimming")],
    )
    def test_unknown_cost_basis_states_no_return(self, signal, expected):
        """An unknown average cost used to become 0.0, so break-even was 0 and
        the advice printed a fabricated "Up 0.00%" (CONSTRAINT #4). The
        signal's advice is kept; the return is said to be unknown."""
        eng = _engine()
        out = eng._generate_robinhood_advice(signal, 104.5, self._pos(avg=None))
        assert expected.lower() in out.lower()
        assert "unknown" in out.lower()
        assert "%" not in out

    def test_unknown_dividends_uses_plain_cost(self):
        eng = _engine()
        unknown = eng._generate_robinhood_advice("BUY", 110.0, self._pos(avg=100.0, divs=None))
        zero = eng._generate_robinhood_advice("BUY", 110.0, self._pos(avg=100.0, divs=0.0))
        assert unknown == zero
        assert "10.00%" in unknown


# ===========================================================================
# 6. The options overlay is gone (options desk left core, 2026-09, step 3d)
# ===========================================================================
class TestNoOptionsOverlay:
    @pytest.mark.parametrize("forecast_price", [120.0, 157.5, 200.0])
    def test_no_option_strategy_key_and_no_hedge_note(self, forecast_price):
        out = _engine().evaluate_security(
            bar=_bar(), fundamentals=_fund(sector="Real Estate"), macro=_macro_riskon(),
            forecast_price=forecast_price, trend_strength=72.0, atr=2.50, garch_vol=0.20,
        )
        assert "Option Strategy" not in out
        assert "OPTIONS HEDGE" not in out["Strategy Explainer Notes"]

    def test_select_options_overlay_is_removed(self):
        assert not hasattr(StrategyEngine, "_select_options_overlay")


# ===========================================================================
# 5b. Audit f0180: the holding-aware advice is built from the BARE signal
# ===========================================================================
class TestRobinhoodAdviceUsesBareSignal:
    """``evaluate_security`` used to hand ``_generate_robinhood_advice`` the
    composed sentence ("BUY: ... (Regime: ...)"), which is in no signal list,
    so every held position was told "Consider trimming"."""

    def _run(self, forecast_price, macro=None):
        pos = RobinhoodPositionDTO("JNJ", shares=10.0, average_cost=100.0, total_dividends=0.0)
        return _engine().evaluate_security(
            bar=_bar(), fundamentals=_fund(), macro=macro or _macro_riskon(),
            forecast_price=forecast_price, trend_strength=72.0, atr=2.50, garch_vol=0.20,
            robinhood_position=pos,
        )

    def test_buy_signal_on_a_held_position_says_accumulate(self):
        out = self._run(168.0)
        assert out["Action Signal"] in {"STRONG BUY", "BUY"}
        assert out["Robinhood Advice"].startswith("Accumulate more")

    def test_kill_switch_hold_override_on_a_held_position_says_maintain(self):
        # A BUY forced to HOLD by the macro kill switch: the advice follows the
        # post-override signal, not the pre-override BUY.
        out = self._run(168.0, macro=_macro_riskon(vix=45.0))
        assert out["Action Signal"] == "HOLD"
        assert out["Robinhood Advice"].startswith("Maintain existing")

    def test_advice_matches_the_helper_on_the_final_signal_for_any_outcome(self):
        eng = _engine()
        out = self._run(120.0)
        pos = RobinhoodPositionDTO("JNJ", shares=10.0, average_cost=100.0, total_dividends=0.0)
        assert out["Robinhood Advice"] == eng._generate_robinhood_advice(
            out["Action Signal"], out["Price"], pos)
