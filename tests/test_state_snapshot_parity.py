"""
tests/test_state_snapshot_parity.py
===================================
Schema pin for ``state_snapshot.json``, written by its one producer,
``main_orchestrator._write_state_snapshot`` (the daemon's
``StateSnapshotStep``), sourcing per-signal fields from ``dashboard_df``
columns (and, in ``DAEMON_AGENTIC_QUEUE_MODE=primary``, from the cycle's
advisory ``Recommendation``s).

This file used to be a cross-writer parity guard against a second producer,
the advisory ``reporting.state_snapshot.write_state_snapshot`` (``main.py``
path). That writer and its half of these tests were archived to ``legacy/``
with ``main.py`` in shrink step 5.5 (the full two-writer version is
``legacy/tests/test_state_snapshot_parity.py``). ``SHARED_SIGNAL_FIELDS`` is
kept as the schema both GUI consumers (Observability / Analytics panels, the
Pilots SymbolDetail page via ``pilots/symbols.py``) rely on.

Every per-signal metric must:

  * be present as a key in every record (stable schema), and
  * serialize as JSON ``null`` — never a fabricated ``0.0`` (CONSTRAINT #4) —
    when the underlying value is genuinely unavailable (its pre-compute inputs
    were absent for that symbol/cycle). ``realized_slippage`` is
    ``evaluation_engine.EvaluationEngine``'s per-symbol implementation-shortfall
    figure (entry vs. arrival price) — the SAME source ``evaluate_portfolio()``
    uses for ``dashboard_df``'s column — sourced from the per-symbol
    closed-trade excursion pre-compute, so it is null only when the symbol has
    no closed trade yet.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pandas as pd
import pytest

import main_orchestrator as mo
from settings import settings

# The three operator metrics this hardening pass cares about most.
_TRIPLET = ("news_sentiment", "realized_slippage", "covar_proxy")

# Per-signal keys the writer must emit with this exact spelling (the schema
# the archived advisory writer also matched). Consumed by the GUI panels, so a
# drift here silently blanks a column.
SHARED_SIGNAL_FIELDS = {
    "symbol",
    "action",
    "kelly_target",
    "score",
    "price",
    "shares",
    "hmm_risk_on",
    "buy_range",
    "sell_range",
    "advisory_action",
    "advisory_conviction",
    "advisory_position_pct",
    "advisory_rationale",
    "value_z",
    "quality_z",
    "lowvol_z",
    "size_z",
    "multifactor_composite",
    "news_sentiment",
    "realized_slippage",
    "covar_proxy",
    "sector",
    "score_components",
    # Reached advisory parity: these were ORCHESTRATOR-only until
    # engine.advisory.evaluate() began threading them onto key_indicators
    # (xsec/news/covar/excursion via pipeline.advisory_inputs.build_context_extras) and the advisory
    # writer began emitting macro_status off Recommendation.macro_regime.
    "macro_status",
    "xsec_12_1m",
    "xsec_momentum_rank",
    "mfe",
    "mae",
    "edge_ratio",
    # Position-sizing decomposition (webapp Strategy Matrix / Symbol Detail
    # "regime sizing impact" views) — reached ORCHESTRATOR parity via
    # pipeline/production_steps.py's Meta_Label_Composite/Regime_Multiplier/
    # Kelly_Target_{Pre,Post}_Regime threading into eval_results + the column
    # projection loop (mirrors the pre-existing Score_Components pattern).
    "meta_label_composite",
    "regime_multiplier",
    "kelly_target_pre_regime",
    "kelly_target_post_regime",
    # Guardrail telemetry (sizing/position_sizer.py) -- reached advisory parity
    # via engine.advisory.Recommendation.sizing_was_capped/
    # .sizing_binding_constraint, threaded through reporting/state_snapshot.py.
    "sizing_was_capped",
    "sizing_binding_constraint",
    # Symbol-rating subsystem diagnostics (rating/symbol_rating_store.py) --
    # both writers source these identically from the shared DB-backed store
    # (reporting/state_snapshot._rating_consecutive_cycles/_rating_is_excluded),
    # not from either orchestrator's own per-cycle computation, so parity here
    # is structural rather than incidental.
    "symbol_rating_consecutive_bad_cycles",
    "symbol_rating_excluded",
    # Forecast-fallback disclosure (forecasting_engine.py::generate_forecast's
    # Forecast_30_Is_Fallback) -- genuinely shared: the advisory writer
    # sources it from engine.advisory.Recommendation.key_indicators
    # ("forecast_is_fallback", threaded from Step 6's fc_results), the
    # orchestrator writer from dashboard_df's Forecast_30_Is_Fallback column
    # (pipeline/production_steps.py::ForecastingStep).
    "forecast_is_fallback",
}

# The four sizing-decomposition fields, tested together below (mirrors _TRIPLET).
_SIZING_QUARTET = (
    "meta_label_composite",
    "regime_multiplier",
    "kelly_target_pre_regime",
    "kelly_target_post_regime",
)

# The (archived) advisory writer (main.py path) had neither a Wikipedia-pageviews
# attention source nor a GDELT sector-heat source wired up -- both
# attention_score and sector_heat_factor are populated only by
# pipeline/production_steps.py, which the orchestrator path runs and the
# advisory path does not. Genuinely orchestrator-only, not an oversight;
# revisit if/when the advisory path grows either source of its own.
ORCHESTRATOR_ONLY_FIELDS: set[str] = {
    "attention_score",
    "sector_heat_factor",
    # Google Trends ASVI (data/trends_stitcher.py::ASVICalculator) is
    # orchestrator-only for the same structural reason as attention_score/
    # sector_heat_factor above: pipeline/production_steps.py::
    # _apply_google_trends_asvi is the sole producer, and the advisory path
    # (main.py) has no Google Trends data source at all -- it never builds
    # or reads a stitched TrendsStore series. Revisit if/when the advisory
    # path grows one.
    "google_trends_asvi",
    # Forecasting rebuild F4 part 2a: per-horizon Monte-Carlo p5/p95 bounds
    # from pipeline/production_steps.py::ForecastingStep (daemon-only; main.py
    # is being retired under shrink step 5).
    "forecast_10_lower",
    "forecast_10_upper",
    "forecast_30_lower",
    "forecast_30_upper",
    "forecast_60_lower",
    "forecast_60_upper",
    "forecast_90_lower",
    "forecast_90_upper",
    # Forecasting rebuild F6a: the published point forecast per horizon plus
    # its fallback / gate-published-naive disclosures, read by
    # pilots/forecasts.py (GET /forecasts). Daemon-only for the same reason as
    # the bands above.
    "forecast_10",
    "forecast_30",
    "forecast_60",
    "forecast_90",
    "forecast_10_is_fallback",
    "forecast_30_is_fallback",
    "forecast_60_is_fallback",
    "forecast_90_is_fallback",
    "forecast_10_gated_naive",
    "forecast_30_gated_naive",
    "forecast_60_gated_naive",
    "forecast_90_gated_naive",
}


# ── Recommendation stub (StateSnapshotStep passes these in primary) ─────────


def _recommendation(symbol: str, **extra_ki) -> SimpleNamespace:
    key_indicators = {"score": 1.0, "garch_vol": 0.2}
    key_indicators.update(extra_ki)
    return SimpleNamespace(
        symbol=symbol,
        action="BUY",
        conviction=0.6,
        suggested_position_pct=0.02,
        rationale="r",
        key_indicators=key_indicators,
        score_components={"momentum": 0.5},
        buy_range="Buy: $10 - $11",
        sell_range="Sell: $12 - $13",
        suggested_exit_pct=0.5,
        sector="Technology",
        macro_regime="RISK ON",
    )


@pytest.fixture()
def orchestrator_signals(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    # Isolate the symbol-rating store reads (reporting/state_snapshot.
    # _rating_consecutive_cycles/_rating_is_excluded) from the real repo DB --
    # a fresh, never-written-to SQLite file has no symbol_rating_events table,
    # so both helpers deterministically degrade to None/False (CONSTRAINT #6),
    # matching tests/test_symbol_rating.py's own missing-table convention.
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'rating_parity.db'}")
    # Row 1: the triplet columns present (round-trip). Row 2: absent (null).
    rows = [
        {
            "Symbol": "AAPL",
            "Action Signal": "BUY",
            "Kelly Target": 0.02,
            "Score": 1.0,
            "Price": 150.0,
            "Shares": 10.0,
            "HMM_Risk_On_Probability": 0.8,
            "buyRange": "Buy: $10 - $11",
            "sellRange": "Sell: $12 - $13",
            "Advisory_Action": "BUY",
            "Advisory_Conviction": 0.6,
            "Advisory_Position_Pct": 0.02,
            "Advisory_Rationale": "r",
            "Value_Z": 1.5,
            "Sector": "Technology",
            "News_Sentiment": 0.42,
            "Realized Slippage": 0.0011,
            "CoVaR Proxy": -0.05,
            "Meta_Label_Composite": 0.0,  # genuine hard-gate — must survive as 0.0, not 1.0/null
            "Regime_Multiplier": 0.75,
            "Kelly_Target_Pre_Regime": 0.04,
            "Kelly_Target_Post_Regime": 0.0,  # clamp(0.04 * 0.75 * 0.0, ...) == 0.0
            "Sizing_Was_Capped": "Yes",
            "Sizing_Binding_Constraint": "kelly_cap",
            "Forecast_30_Is_Fallback": True,
            "Forecast_10_Lower": 142.0,
            "Forecast_10_Upper": 158.0,
            "Forecast_30_Lower": 135.0,
            "Forecast_30_Upper": 165.0,
            "Forecast_60_Lower": 128.0,
            "Forecast_60_Upper": 172.0,
            "Forecast_90_Lower": 120.0,
            "Forecast_90_Upper": 180.0,
        },
        {
            "Symbol": "MSFT",
            "Action Signal": "HOLD",
            "Price": 300.0,
            "Shares": 0.0,
            # News_Sentiment / Realized Slippage / CoVaR Proxy / the sizing
            # quartet absent → null. Sizing_Was_Capped/Sizing_Binding_Constraint
            # ALSO absent here -- mirrors a dead-lettered ticker in the real
            # pipeline (pipeline/production_steps.py defaults these to None,
            # never ""/fabricated False -- see TestSizingGuardrailNullSafety
            # below, which locks in that this must round-trip as null, not false).
            # Forecast_30_Is_Fallback likewise absent -- mirrors a row that
            # never reached ForecastingStep (Price was 0/missing this cycle).
        },
    ]
    final_df = pd.DataFrame(rows)
    mo._write_state_snapshot({"market_regime": "RISK ON"}, final_df, ["AAPL", "MSFT"])
    snap = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
    return snap["signals"]


def _by_symbol(signals, symbol):
    return next(s for s in signals if s["symbol"] == symbol)


# ── Shared-field key-set parity ─────────────────────────────────────────────


class TestSharedKeyParity:
    def test_orchestrator_emits_all_shared_fields(self, orchestrator_signals):
        keys = set(orchestrator_signals[0])
        missing = SHARED_SIGNAL_FIELDS - keys
        assert not missing, f"orchestrator writer missing shared fields: {missing}"

    def test_orchestrator_superset_documented(self, orchestrator_signals):
        """The orchestrator adds exactly the documented superset fields on top of
        the shared set — anything else new should be added to
        SHARED_SIGNAL_FIELDS or ORCHESTRATOR_ONLY_FIELDS."""
        keys = set(orchestrator_signals[0])
        extra = keys - SHARED_SIGNAL_FIELDS
        undocumented = extra - ORCHESTRATOR_ONLY_FIELDS
        assert not undocumented, (
            "orchestrator emits undocumented per-signal fields "
            f"{undocumented}; add them to SHARED_SIGNAL_FIELDS or "
            "ORCHESTRATOR_ONLY_FIELDS."
        )


# ── The three operator metrics: present + null-honest ───────────────────────


class TestTripletPresence:

    def test_orchestrator_has_triplet_keys(self, orchestrator_signals):
        for key in _TRIPLET:
            assert key in orchestrator_signals[0], f"orchestrator missing {key}"


class TestTripletNullHonesty:

    def test_orchestrator_triplet_round_trips_when_present(self, orchestrator_signals):
        sig = _by_symbol(orchestrator_signals, "AAPL")
        assert sig["news_sentiment"] == pytest.approx(0.42)
        assert sig["realized_slippage"] == pytest.approx(0.0011)
        assert sig["covar_proxy"] == pytest.approx(-0.05)

    def test_orchestrator_triplet_is_null_when_absent(self, orchestrator_signals):
        sig = _by_symbol(orchestrator_signals, "MSFT")
        for key in _TRIPLET:
            assert sig[key] is None, f"{key} must be null when the column is absent"
            assert sig[key] != 0.0


class TestSizingQuartetPresence:

    def test_orchestrator_has_sizing_keys(self, orchestrator_signals):
        for key in _SIZING_QUARTET:
            assert key in orchestrator_signals[0], f"orchestrator missing {key}"


class TestSizingQuartetNullHonesty:
    """Mirrors TestTripletNullHonesty. The load-bearing case here is a GENUINE
    0.0 (a MetaLabeler hard-gate, or a regime multiplier zeroing sizing) —
    it must round-trip as 0.0, distinct from both a fabricated 1.0 default
    and a null "not computed" (CONSTRAINT #4)."""

    def test_orchestrator_sizing_round_trips_including_a_genuine_zero(self, orchestrator_signals):
        sig = _by_symbol(orchestrator_signals, "AAPL")
        assert sig["meta_label_composite"] == 0.0
        assert sig["meta_label_composite"] is not None
        assert sig["regime_multiplier"] == pytest.approx(0.75)
        assert sig["kelly_target_pre_regime"] == pytest.approx(0.04)
        assert sig["kelly_target_post_regime"] == 0.0
        assert sig["kelly_target_post_regime"] is not None

    def test_orchestrator_sizing_is_null_when_absent(self, orchestrator_signals):
        sig = _by_symbol(orchestrator_signals, "MSFT")
        for key in _SIZING_QUARTET:
            assert sig[key] is None, f"{key} must be null when the column is absent"


class TestForecastIsFallbackParity:
    """forecast_is_fallback discloses whether the Forecast_30 price target
    behind forecast_30d_pct is a genuine model-derived prediction or
    ForecastingEngine._blend_with_skill's every-model-failed fallback to
    current_price (see forecasting_engine.py::generate_forecast). The
    writer must round-trip True->1.0/False->0.0/absent->null identically."""

    def test_orchestrator_round_trips_true(self, orchestrator_signals):
        sig = _by_symbol(orchestrator_signals, "AAPL")
        assert sig["forecast_is_fallback"] == 1.0

    def test_orchestrator_is_null_when_absent(self, orchestrator_signals):
        sig = _by_symbol(orchestrator_signals, "MSFT")
        assert sig["forecast_is_fallback"] is None

    def test_orchestrator_round_trips_false(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'rating_parity2.db'}")
        rows = [{
            "Symbol": "AAPL", "Action Signal": "BUY", "Price": 150.0,
            "Forecast_30_Is_Fallback": False,
        }]
        mo._write_state_snapshot({"market_regime": "RISK ON"}, pd.DataFrame(rows), ["AAPL"])
        sig = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))["signals"][0]
        assert sig["forecast_is_fallback"] == 0.0
        assert sig["forecast_is_fallback"] is not None


class TestSizingGuardrailNullSafety:
    """Regression coverage for the fixed dead-letter fabrication bug: a
    ticker missing sizing telemetry entirely (dead-lettered this cycle, or
    simply not a BUY) must round-trip as JSON
    null, never the ACTIVE FALSE CLAIM ``sizing_was_capped: false``
    (CONSTRAINT #4). A ticker that genuinely WAS capped must round-trip its
    real True/constraint-name, not just be "present" in the key set."""

    def test_orchestrator_sizing_was_capped_true_round_trips(self, orchestrator_signals):
        sig = _by_symbol(orchestrator_signals, "AAPL")
        assert sig["sizing_was_capped"] is True
        assert sig["sizing_binding_constraint"] == "kelly_cap"

    def test_orchestrator_sizing_was_capped_is_null_when_absent(self, orchestrator_signals):
        """MSFT's Sizing_Was_Capped/Sizing_Binding_Constraint are absent from
        the fixture row entirely -- mirrors a dead-lettered ticker. Must be
        null, NOT false -- a plain str(x).lower()=="yes" coercion would
        collapse this into a fabricated "no ceiling bound" claim."""
        sig = _by_symbol(orchestrator_signals, "MSFT")
        assert sig["sizing_was_capped"] is None
        assert sig["sizing_binding_constraint"] is None


# ── macro_kill_switch passthrough ────────────────────────────────────────────


class TestMacroKillSwitchPassthrough:
    def test_orchestrator_emits_macro_kill_switch_key_when_passed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        final_df = pd.DataFrame([{"Symbol": "AAPL", "Action Signal": "BUY"}])
        mo._write_state_snapshot(
            {"market_regime": "RISK ON"}, final_df, ["AAPL"], macro_kill_switch=True,
        )
        snap = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
        assert "macro_kill_switch" in snap
        assert snap["macro_kill_switch"] is True

    def test_orchestrator_macro_kill_switch_defaults_none_when_not_passed(
        self, tmp_path, monkeypatch
    ):
        """The caller-omitted default is None (unknown), never a fabricated
        False that would read as 'confirmed not tripped'."""
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        final_df = pd.DataFrame([{"Symbol": "AAPL", "Action Signal": "BUY"}])
        mo._write_state_snapshot({"market_regime": "RISK ON"}, final_df, ["AAPL"])
        snap = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
        assert "macro_kill_switch" in snap
        assert snap["macro_kill_switch"] is None


# ── Step 5.3: the two advisory-only fields arrive with DAEMON_AGENTIC_QUEUE_MODE=primary ──

# Only the (now archived) advisory writer had these until step 5.3. With the
# daemon the primary agentic writer, the orchestrator writer emits them too --
# but only when StateSnapshotStep passes the cycle's recommendations
# (primary), so off/shadow snapshots are unchanged.
PRIMARY_MODE_SIGNAL_FIELDS = ("garch_vol", "suggested_exit_pct", "advisory_forecast_effects",
                              "advisory_headline", "advisory_evidence_status", "advisory_evidence_note")


class TestPrimaryModeAdvisoryFields:
    def _orchestrator(self, tmp_path, monkeypatch, recommendations):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'rating_parity.db'}")
        final_df = pd.DataFrame([
            {"Symbol": "AAPL", "Action Signal": "BUY", "Price": 150.0, "Shares": 10.0},
            {"Symbol": "MSFT", "Action Signal": "HOLD", "Price": 300.0, "Shares": 0.0},
        ])
        kwargs = {} if recommendations is None else {"recommendations": recommendations}
        mo._write_state_snapshot({"market_regime": "RISK ON"}, final_df, ["AAPL", "MSFT"], **kwargs)
        return json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))["signals"]

    def test_orchestrator_emits_the_recommendation_values(self, tmp_path, monkeypatch):
        rec = _recommendation("AAPL")  # garch_vol 0.2, suggested_exit_pct 0.5
        sig = _by_symbol(self._orchestrator(tmp_path, monkeypatch, [rec]), "AAPL")
        assert sig["garch_vol"] == pytest.approx(0.2)
        assert sig["suggested_exit_pct"] == pytest.approx(0.5)

    def test_symbol_without_a_recommendation_is_null_not_zero(self, tmp_path, monkeypatch):
        sig = _by_symbol(self._orchestrator(tmp_path, monkeypatch, [_recommendation("AAPL")]), "MSFT")
        for key in PRIMARY_MODE_SIGNAL_FIELDS:
            assert sig[key] is None

    def test_missing_garch_in_key_indicators_is_null(self, tmp_path, monkeypatch):
        rec = _recommendation("AAPL")
        rec.key_indicators.pop("garch_vol")
        sig = _by_symbol(self._orchestrator(tmp_path, monkeypatch, [rec]), "AAPL")
        assert sig["garch_vol"] is None

    def test_without_recommendations_the_keys_are_absent(self, tmp_path, monkeypatch):
        """off/shadow: the orchestrator snapshot is unchanged."""
        for sig in self._orchestrator(tmp_path, monkeypatch, None):
            for key in PRIMARY_MODE_SIGNAL_FIELDS:
                assert key not in sig


class TestOrchestratorStrategyScore:
    """The daemon snapshot's ``score`` is StrategyEngine's own score. It used
    to be NaN for every row (docs/known_issues/daemon_strategy_score_always_nan.md)
    and a fabricated 0.0 when the column was absent."""

    def test_round_trips_when_present(self, orchestrator_signals):
        assert _by_symbol(orchestrator_signals, "AAPL")["score"] == pytest.approx(1.0)

    def test_is_null_when_absent(self, orchestrator_signals):
        sig = _by_symbol(orchestrator_signals, "MSFT")
        assert sig["score"] is None
        assert sig["score"] != 0.0

    def test_nan_score_is_null_and_snapshot_is_strict_json(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'rating_parity.db'}")
        final_df = pd.DataFrame([
            {"Symbol": "AAPL", "Action Signal": "HOLD", "Score": float("nan"), "Price": 150.0, "Shares": 0.0},
        ])
        mo._write_state_snapshot({"market_regime": "RISK ON"}, final_df, ["AAPL"])
        raw = (tmp_path / "state_snapshot.json").read_text(encoding="utf-8")
        snap = json.loads(raw)
        assert snap["signals"][0]["score"] is None
        assert '"score": NaN' not in raw


class TestOrchestratorForecastBands:
    """Forecasting rebuild F4 part 2a: per-horizon Forecast_{10,30,60,90}_{Lower,Upper}
    bands persist onto state_snapshot.json signals[] as forecast_{h}_{lower,upper}
    when present and serialize as JSON null (never 0.0) when absent or NaN."""

    _BAND_KEYS = (
        "forecast_10_lower", "forecast_10_upper",
        "forecast_30_lower", "forecast_30_upper",
        "forecast_60_lower", "forecast_60_upper",
        "forecast_90_lower", "forecast_90_upper",
    )

    def test_round_trips_when_present(self, orchestrator_signals):
        sig = _by_symbol(orchestrator_signals, "AAPL")
        assert sig["forecast_10_lower"] == pytest.approx(142.0)
        assert sig["forecast_10_upper"] == pytest.approx(158.0)
        assert sig["forecast_30_lower"] == pytest.approx(135.0)
        assert sig["forecast_30_upper"] == pytest.approx(165.0)
        assert sig["forecast_60_lower"] == pytest.approx(128.0)
        assert sig["forecast_60_upper"] == pytest.approx(172.0)
        assert sig["forecast_90_lower"] == pytest.approx(120.0)
        assert sig["forecast_90_upper"] == pytest.approx(180.0)

    def test_is_null_when_absent(self, orchestrator_signals):
        sig = _by_symbol(orchestrator_signals, "MSFT")
        for key in self._BAND_KEYS:
            assert sig[key] is None, f"{key} must be null when absent"
            assert sig[key] != 0.0


class TestOrchestratorPublishedForecasts:
    """Forecasting rebuild F6a: Forecast_{h} and its two disclosure flags
    persist as forecast_{h} / forecast_{h}_is_fallback / forecast_{h}_gated_naive,
    null (never 0.0) when absent."""

    _KEYS = tuple(
        f"forecast_{h}{suffix}"
        for h in (10, 30, 60, 90)
        for suffix in ("", "_is_fallback", "_gated_naive")
    )

    def _signals(self, tmp_path, monkeypatch, rows):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'rating_parity.db'}")
        mo._write_state_snapshot({"market_regime": "RISK ON"}, pd.DataFrame(rows), ["AAPL", "MSFT"])
        return json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))["signals"]

    def test_round_trips_when_present(self, tmp_path, monkeypatch):
        sigs = self._signals(tmp_path, monkeypatch, [{
            "Symbol": "AAPL", "Action Signal": "BUY", "Price": 150.0,
            "Forecast_10": 151.0, "Forecast_30": 155.5, "Forecast_60": 160.0, "Forecast_90": 150.0,
            "Forecast_10_Is_Fallback": False, "Forecast_30_Is_Fallback": False,
            "Forecast_60_Is_Fallback": False, "Forecast_90_Is_Fallback": True,
            "Forecast_30_Gated_Naive": True,
        }])
        sig = _by_symbol(sigs, "AAPL")
        assert sig["forecast_30"] == pytest.approx(155.5)
        assert sig["forecast_90"] == pytest.approx(150.0)
        assert sig["forecast_10_is_fallback"] == 0.0
        assert sig["forecast_90_is_fallback"] == 1.0
        assert sig["forecast_30_gated_naive"] == 1.0
        assert sig["forecast_10_gated_naive"] is None

    def test_is_null_when_absent(self, tmp_path, monkeypatch):
        sigs = self._signals(tmp_path, monkeypatch, [
            {"Symbol": "MSFT", "Action Signal": "HOLD", "Price": 300.0, "Forecast_30": float("nan")},
        ])
        sig = _by_symbol(sigs, "MSFT")
        for key in self._KEYS:
            assert sig[key] is None, f"{key} must be null when absent"


class TestAdvisoryForecastEffectsField:
    """Forecasting rebuild F6a: Recommendation.forecast_effects reaches the
    primary-mode snapshot as a list ([] = no rule fired, null = no rec)."""

    def _signals(self, tmp_path, monkeypatch, recs):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'rating_parity.db'}")
        final_df = pd.DataFrame([
            {"Symbol": "AAPL", "Action Signal": "BUY", "Price": 150.0, "Shares": 10.0},
            {"Symbol": "MSFT", "Action Signal": "HOLD", "Price": 300.0, "Shares": 0.0},
        ])
        mo._write_state_snapshot(
            {"market_regime": "RISK ON"}, final_df, ["AAPL", "MSFT"], recommendations=recs,
        )
        return json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))["signals"]

    def test_effects_round_trip_and_missing_rec_is_null(self, tmp_path, monkeypatch):
        rec = _recommendation("AAPL")
        rec.forecast_effects = ("case_a_exit",)
        sigs = self._signals(tmp_path, monkeypatch, [rec])
        assert _by_symbol(sigs, "AAPL")["advisory_forecast_effects"] == ["case_a_exit"]
        assert _by_symbol(sigs, "MSFT")["advisory_forecast_effects"] is None

    def test_no_effect_is_empty_list_not_null(self, tmp_path, monkeypatch):
        rec = _recommendation("AAPL")
        rec.forecast_effects = ()
        sigs = self._signals(tmp_path, monkeypatch, [rec])
        assert _by_symbol(sigs, "AAPL")["advisory_forecast_effects"] == []


# ── Macro fields come from the live MacroEconomicDTO, not the raw FRED dict ──
#
# docs/known_issues/state_snapshot_macro_fields_from_raw_dict.md: macro_raw
# (DataEngine.fetch_macro_raw) only ever carries T10Y2Y/BAMLH0A0HYM2/UNRATE/
# VIXCLS, so reading hmm_risk_on_probability / market_regime / sahm_rule from
# it always gave None / "UNKNOWN" / a fabricated 0.0 while the risk gate saw
# the DTO's real values.


def _strict_json(path):
    """json.loads that refuses the non-standard NaN/Infinity tokens."""
    def _reject(token):
        raise ValueError(f"non-standard JSON constant {token!r}")
    return json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject)


def _bare_run_context():
    from datetime import datetime

    from pipeline.context import RunContext

    return RunContext(
        force_account=False, started_at=datetime.now(), watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda *a, **k: None,
        build_macro_dto_fn=lambda *a, **k: None, get_provider_fn=lambda *a, **k: None,
        fetch_bars_fn=lambda *a, **k: {}, build_context_extras_fn=lambda *a, **k: {},
        advisory_evaluate_fn=lambda *a, **k: None,
    )


class TestMacroFieldsFromLiveDto:
    _LIVE_RAW = {"T10Y2Y": 0.42, "BAMLH0A0HYM2": 3.1, "UNRATE": 4.1, "VIXCLS": 17.5}

    def _snap(self, tmp_path, monkeypatch, macro_raw=None, final_df=None, **kwargs):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        if final_df is None:
            final_df = pd.DataFrame([{"Symbol": "AAPL", "Action Signal": "BUY"}])
        raw = dict(self._LIVE_RAW) if macro_raw is None else macro_raw
        mo._write_state_snapshot(raw, final_df, ["AAPL"], **kwargs)
        return _strict_json(tmp_path / "state_snapshot.json")

    def test_dto_hmm_probability_reaches_snapshot(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch, hmm_risk_on_probability=0.37)
        assert snap["hmm_risk_on_probability"] == pytest.approx(0.37)

    def test_genuine_zero_probability_is_kept_not_nulled(self, tmp_path, monkeypatch):
        """0.0 is the live 2026-11-16 value (risk-off = 1.0, every buy blocked);
        it must read as 0.0, not as 'HMM did not run'."""
        snap = self._snap(tmp_path, monkeypatch, hmm_risk_on_probability=0.0)
        assert snap["hmm_risk_on_probability"] == 0.0

    def test_probability_null_when_hmm_did_not_run(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch, hmm_risk_on_probability=None)
        assert snap["hmm_risk_on_probability"] is None

    def test_non_finite_probability_is_null(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch, hmm_risk_on_probability=float("nan"))
        assert snap["hmm_risk_on_probability"] is None

    def test_dto_market_regime_wins_over_raw_dict(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch, macro_raw={"market_regime": "RISK ON"},
                          market_regime="NEUTRAL")
        assert snap["market_regime"] == "NEUTRAL"

    def test_market_regime_unknown_when_nothing_supplies_it(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch)
        assert snap["market_regime"] == "UNKNOWN"

    def test_dto_sahm_reaches_snapshot(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch, sahm_rule=0.23)
        assert snap["sahm_rule"] == pytest.approx(0.23)

    def test_sahm_null_not_zero_when_unavailable(self, tmp_path, monkeypatch):
        """macro_raw has no SAHMREALTIME key: the old writer fabricated 0.0."""
        snap = self._snap(tmp_path, monkeypatch)
        assert snap["sahm_rule"] is None

    def test_real_fred_readings_pass_through(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch, macro_fabricated_keys=frozenset())
        assert snap["vix"] == pytest.approx(17.5)
        assert snap["yield_curve"] == pytest.approx(0.42)
        assert snap["high_yield_oas"] == pytest.approx(3.1)

    def test_genuine_zero_yield_curve_is_kept(self, tmp_path, monkeypatch):
        raw = dict(self._LIVE_RAW, T10Y2Y=0.0)
        snap = self._snap(tmp_path, monkeypatch, macro_raw=raw)
        assert snap["yield_curve"] == 0.0

    def test_missing_fred_keys_are_null_not_zero(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch, macro_raw={})
        assert snap["vix"] is None
        assert snap["yield_curve"] is None
        assert snap["high_yield_oas"] is None

    def test_fabricated_fallback_values_are_null(self, tmp_path, monkeypatch):
        """DataEngine's hardcoded fallback (VIXCLS=15.0 ...) must never be
        published as a reading."""
        raw = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.5, "UNRATE": 3.8, "VIXCLS": 15.0}
        snap = self._snap(tmp_path, monkeypatch, macro_raw=raw,
                          macro_fabricated_keys=frozenset({"VIXCLS"}))
        assert snap["vix"] is None
        assert snap["yield_curve"] == pytest.approx(0.5)  # real, not in the set
        snap = self._snap(tmp_path, monkeypatch, macro_raw=raw,
                          macro_fabricated_keys=frozenset(raw))
        assert (snap["vix"], snap["yield_curve"], snap["high_yield_oas"]) == (None, None, None)

    def test_per_signal_hmm_risk_on_nan_is_null_and_file_is_strict_json(self, tmp_path, monkeypatch):
        final_df = pd.DataFrame([
            {"Symbol": "AAPL", "Action Signal": "BUY", "HMM_Risk_On_Probability": float("nan")},
            {"Symbol": "MSFT", "Action Signal": "HOLD", "HMM_Risk_On_Probability": 0.0},
            {"Symbol": "XOM", "Action Signal": "HOLD", "HMM_Risk_On_Probability": 0.64},
        ])
        snap = self._snap(tmp_path, monkeypatch, final_df=final_df)  # strict loader
        assert _by_symbol(snap["signals"], "AAPL")["hmm_risk_on"] is None
        assert _by_symbol(snap["signals"], "MSFT")["hmm_risk_on"] == 0.0
        assert _by_symbol(snap["signals"], "XOM")["hmm_risk_on"] == pytest.approx(0.64)

    def test_per_signal_hmm_risk_on_missing_column_is_null(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch)
        assert _by_symbol(snap["signals"], "AAPL")["hmm_risk_on"] is None

    _NUMERIC_COLS = {
        "Kelly Target": "kelly_target",
        "Price": "price",
        "Advisory_Conviction": "advisory_conviction",
        "Advisory_Position_Pct": "advisory_position_pct",
        "HMM_Risk_On_Probability": "hmm_risk_on",
    }

    def test_nan_numeric_columns_are_null_and_file_is_strict_json(self, tmp_path, monkeypatch):
        """kelly_target / price / advisory_* used float(x or 0.0): NaN leaked
        as a bare NaN token (NaN is truthy). Shares NaN goes through the
        writer-wide sanitiser."""
        nan = float("nan")
        row = {"Symbol": "AAPL", "Action Signal": "BUY", "Shares": nan, "Score": float("inf")}
        row.update({col: nan for col in self._NUMERIC_COLS})
        snap = self._snap(tmp_path, monkeypatch, final_df=pd.DataFrame([row]))  # strict loader
        sig = _by_symbol(snap["signals"], "AAPL")
        for key in self._NUMERIC_COLS.values():
            assert sig[key] is None, key
        assert sig["shares"] is None
        assert sig["score"] is None

    def test_missing_numeric_columns_are_null_not_zero(self, tmp_path, monkeypatch):
        snap = self._snap(tmp_path, monkeypatch)  # frame has only Symbol/Action Signal
        sig = _by_symbol(snap["signals"], "AAPL")
        for key in self._NUMERIC_COLS.values():
            assert sig[key] is None, key

    def test_real_and_zero_numeric_values_pass_through(self, tmp_path, monkeypatch):
        row = {"Symbol": "AAPL", "Action Signal": "HOLD", "Kelly Target": 0.0, "Price": 151.25,
               "Advisory_Conviction": 0.72, "Advisory_Position_Pct": 0.0}
        sig = _by_symbol(self._snap(tmp_path, monkeypatch, final_df=pd.DataFrame([row]))["signals"],
                         "AAPL")
        assert sig["kelly_target"] == 0.0
        assert sig["price"] == pytest.approx(151.25)
        assert sig["advisory_conviction"] == pytest.approx(0.72)
        assert sig["advisory_position_pct"] == 0.0

    def test_history_copy_is_strict_json_too(self, tmp_path, monkeypatch):
        row = {"Symbol": "AAPL", "Action Signal": "BUY", "Price": float("nan")}
        self._snap(tmp_path, monkeypatch, final_df=pd.DataFrame([row]))
        copies = list((tmp_path / "history").glob("*.json"))
        assert copies, "rotate_snapshot wrote no history copy"
        for path in copies:
            _strict_json(path)

    @pytest.mark.parametrize("flag", [True, False, None])
    def test_macro_data_unavailable_key(self, tmp_path, monkeypatch, flag):
        snap = self._snap(tmp_path, monkeypatch, macro_data_unavailable=flag)
        assert "macro_data_unavailable" in snap
        assert snap["macro_data_unavailable"] is flag


class TestJsonSafe:
    def test_replaces_non_finite_recursively(self):
        import numpy as np

        out = mo._json_safe({"a": float("nan"), "b": [1.0, float("inf"), np.float64("nan")],
                             "c": {"d": -float("inf"), "e": "x", "f": 0.0, "g": None, "h": True}})
        assert out == {"a": None, "b": [1.0, None, None],
                       "c": {"d": None, "e": "x", "f": 0.0, "g": None, "h": True}}
        json.dumps(out, allow_nan=False)


class TestStateSnapshotStepThreadsLiveDto:
    """StateSnapshotStep hands the writer the DTO's values and the data
    engine's fabricated-key set (writer patched, kwargs captured)."""

    def _run(self, monkeypatch, tmp_path, macro_dto, market, macro_raw=None, extras=None):
        import main_orchestrator
        from pipeline.production_steps import StateSnapshotStep

        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path, raising=False)
        seen: dict = {}
        monkeypatch.setattr(main_orchestrator, "_write_state_snapshot",
                            lambda *a, **kw: seen.update(kw))
        monkeypatch.setattr(main_orchestrator, "generate_html_report",
                            lambda *a, **kw: seen.update(_report_args=a, _report=kw))
        ctx = _bare_run_context()
        ctx.market = market
        ctx.symbols = []
        ctx.macro_raw = dict(self.MACRO_RAW) if macro_raw is None else macro_raw
        ctx.macro_dto = macro_dto
        ctx.context_extras.update(extras or {})
        ctx.dashboard_df = pd.DataFrame()
        StateSnapshotStep().run(ctx)
        return seen

    MACRO_RAW = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.5, "UNRATE": 3.8, "VIXCLS": 15.0}

    @staticmethod
    def _dto(**kw):
        from dto_models import MacroEconomicDTO
        base = dict(yield_curve_10y_2y=0.4, high_yield_oas=3.0, inflation_rate=2.5,
                    vix_value=17.0, sahm_rule_indicator=0.12,
                    hmm_risk_on_probability=0.0, hmm_regime_state="Bear")
        base.update(kw)
        return MacroEconomicDTO(**base)

    def test_dto_values_and_fabricated_keys_are_passed(self, monkeypatch, tmp_path):
        dto = self._dto(sahm_used_fallback=False)
        market = SimpleNamespace()
        seen = self._run(monkeypatch, tmp_path, dto, market,
                         extras={"macro_raw_fabricated_keys": frozenset({"VIXCLS"})})
        assert seen["hmm_risk_on_probability"] == 0.0
        assert seen["market_regime"] == dto.market_regime
        assert seen["hmm_regime_state"] == "Bear"
        assert seen["sahm_rule"] == pytest.approx(0.12)
        assert seen["macro_fabricated_keys"] == frozenset({"VIXCLS"})

    def test_fallback_or_undisclosed_sahm_is_not_passed(self, monkeypatch, tmp_path):
        market = SimpleNamespace(last_macro_raw_fabricated_keys=frozenset())
        for flag in (True, None):
            seen = self._run(monkeypatch, tmp_path, self._dto(sahm_used_fallback=flag), market)
            assert seen["sahm_rule"] is None

    def test_no_dto_passes_none_everywhere(self, monkeypatch, tmp_path):
        seen = self._run(monkeypatch, tmp_path, None, None)
        for key in ("hmm_risk_on_probability", "market_regime", "sahm_rule",
                    "macro_fabricated_keys", "macro_kill_switch", "hmm_regime_state",
                    "macro_data_unavailable"):
            assert seen[key] is None, key

    def test_data_unavailable_flag_is_passed(self, monkeypatch, tmp_path):
        market = SimpleNamespace(last_macro_raw_fabricated_keys=frozenset())
        for flag in (True, False):
            seen = self._run(monkeypatch, tmp_path, self._dto(data_unavailable=flag), market)
            assert seen["macro_data_unavailable"] is flag

    # ── HTML report: same sourcing as the snapshot (no 0.5 / 3.5 / 0.3 placeholders) ──

    def test_report_gets_real_readings_when_measured(self, monkeypatch, tmp_path):
        market = SimpleNamespace(last_macro_raw_fabricated_keys=frozenset())
        dto = self._dto(sahm_used_fallback=False)
        seen = self._run(monkeypatch, tmp_path, dto, market,
                         macro_raw={"T10Y2Y": 0.42, "BAMLH0A0HYM2": 3.1, "VIXCLS": 17.0})
        rep = seen["_report"]
        assert rep["yield_curve"] == pytest.approx(0.42)
        assert rep["credit_spread"] == pytest.approx(3.1)
        assert rep["sahm_rule"] == pytest.approx(0.12)
        # DGS10 / CPIAUCSL_YoY are never in macro_raw -> no invented real yield
        assert rep["real_yield"] is None
        assert seen["_report_args"][1] == dto.market_regime  # empty frame -> DTO regime

    def test_report_gets_none_for_fabricated_missing_or_fallback(self, monkeypatch, tmp_path):
        market = SimpleNamespace()
        seen = self._run(monkeypatch, tmp_path, self._dto(sahm_used_fallback=True), market,
                         extras={"macro_raw_fabricated_keys": frozenset(self.MACRO_RAW)})
        rep = seen["_report"]
        assert (rep["yield_curve"], rep["credit_spread"], rep["sahm_rule"], rep["real_yield"]) == (
            None, None, None, None)
        seen = self._run(monkeypatch, tmp_path, None, None, macro_raw={})
        rep = seen["_report"]
        assert rep["yield_curve"] is None and rep["credit_spread"] is None
        assert seen["_report_args"][1] == "UNKNOWN"  # was a fabricated "NEUTRAL"


class TestHtmlReportRendersUnavailableMacro:
    def test_none_macro_values_render_as_unavailable(self, tmp_path):
        from diagnostics_and_visuals import generate_html_report

        out = tmp_path / "report.html"
        generate_html_report([], "UNKNOWN", str(out), audit_log={"status": "x", "findings": []})
        html = out.read_text(encoding="utf-8")
        assert "10Y-2Y: unavailable" in html
        assert "HY OAS: unavailable" in html
        assert "Sahm: unavailable" in html

    def test_real_values_still_render(self, tmp_path):
        from diagnostics_and_visuals import generate_html_report

        out = tmp_path / "report.html"
        generate_html_report([], "RISK ON", str(out), yield_curve=0.42, credit_spread=3.1,
                             sahm_rule=0.0, audit_log={"status": "x", "findings": []})
        html = out.read_text(encoding="utf-8")
        assert "10Y-2Y: 0.42%" in html and "HY OAS: 3.10%" in html
        assert "Sahm: 0.00" in html  # a genuine 0.0 is a reading, not "unavailable"


class TestMacroStepDisclosesSahmFallback:
    """MacroStep records on the DTO whether the Sahm reading was MacroEngine's
    fallback, so the snapshot can publish null instead of 0.0."""

    @pytest.mark.parametrize("used_fallback", [True, False])
    def test_flag_on_dto(self, used_fallback):
        from pipeline.production_steps import MacroStep

        class _FakeMacroEngine:
            def _calculate_sahm_rule_detailed(self):
                return 0.0, used_fallback

            def run_macro_killswitch(self, *a, **k):
                return None

            def compute_hmm_risk_on_probability(self, *a, **k):
                return {"risk_on_probability": 0.0, "regime_state_label": "Bear"}

        ctx = _bare_run_context()
        ctx.engine_context = SimpleNamespace(macro_engine=_FakeMacroEngine())
        ctx.market = SimpleNamespace(last_macro_raw_fabricated_keys=frozenset())
        ctx.macro_raw = {"T10Y2Y": 0.4, "BAMLH0A0HYM2": 3.0, "UNRATE": 4.0, "VIXCLS": 17.0}
        ctx.tech_raw = {}
        MacroStep().run(ctx)
        assert ctx.macro_dto.sahm_used_fallback is used_fallback
        assert ctx.macro_dto.hmm_risk_on_probability == 0.0


# ── Top-level orchestrator-only field: input_coverage ───────────────────────

# Top-level snapshot keys written only by the (one) orchestrator writer. The
# archived advisory writer never had StrategyEvalStep's per-cycle scoring
# telemetry, so this is orchestrator-only by construction.
ORCHESTRATOR_ONLY_TOP_LEVEL_FIELDS: set[str] = {
    # StrategyEvalStep per-column missing-input counts (before any fill) +
    # scoring_path ("vectorized" | "per_ticker_fallback"), scoring_path_error,
    # per_ticker_scored -- pipeline/production_steps.py::_compute_input_coverage.
    "input_coverage",
    # Signal modules with live weight that are not deployable / unknown / never
    # validated -- shared/live_weight_deployability.py (observability only).
    "live_weight_deployability",
    # Open main_pipeline paper positions whose SELL was rejected for a stale
    # quote this ET session -- execution/stale_quote_rejects.py (telemetry only).
    "paper_stuck_exits",
    # Open main_pipeline paper positions partly closed this ET session by the
    # paper participation cap -- main_orchestrator._paper_partial_exits_for_snapshot.
    "paper_partial_exits",
    # The weights the cycle's scores were aggregated with, and the dynamic
    # signal-weight decision block -- StrategyEvalStep via
    # signals/dynamic_weights.py (plan .claude/dynamic_signal_weights_implementation_plan.md).
    "signal_weights_used",
    "dynamic_signal_weights",
    # PaperCorporateActionsStep's per-cycle summary + outstanding ledger items
    # -- execution/paper_corporate_actions.py::snapshot_summary.
    "paper_corporate_actions",
}


class TestInputCoverageTopLevelField:
    def _write(self, tmp_path, monkeypatch, **kw):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'r.db'}")
        df = pd.DataFrame([{"Symbol": "AAPL", "Action Signal": "BUY", "Price": 1.0}])
        mo._write_state_snapshot({}, df, ["AAPL"], **kw)
        text = (tmp_path / "state_snapshot.json").read_text(encoding="utf-8")
        return json.loads(text), text

    def test_round_trips_when_present(self, tmp_path, monkeypatch):
        cov = {
            "rows": 3,
            "missing": {"Aroon Oscillator": 2, "GARCH_Vol": 0},
            "absent_columns": [],
            "scoring_path": "per_ticker_fallback",
            "scoring_path_error": "KeyError",
            "per_ticker_scored": 3,
        }
        snap, _ = self._write(tmp_path, monkeypatch, input_coverage=cov)
        assert snap["input_coverage"] == cov

    def test_null_when_absent_never_a_fabricated_all_present(self, tmp_path, monkeypatch):
        snap, _ = self._write(tmp_path, monkeypatch)
        assert "input_coverage" in snap and snap["input_coverage"] is None

    def test_non_finite_values_are_null_and_file_is_strict_json(self, tmp_path, monkeypatch):
        cov = {"rows": 1, "missing": {"x": float("nan")}, "scoring_path": "vectorized"}
        snap, text = self._write(tmp_path, monkeypatch, input_coverage=cov)
        assert snap["input_coverage"]["missing"]["x"] is None
        assert "NaN" not in text

    def test_documented_as_orchestrator_only(self, tmp_path, monkeypatch):
        snap, _ = self._write(tmp_path, monkeypatch, input_coverage={"rows": 0})
        assert ORCHESTRATOR_ONLY_TOP_LEVEL_FIELDS <= set(snap)


class TestRatingExcludedUnknownHolding:
    """B5 follow-up (docs/known_issues/symbol_rating_unknown_holding_recorded_not_held_2026_11.md):
    NaN ``Robinhood Shares`` (the account snapshot was unknown this cycle) must
    not report ``symbol_rating_excluded: true`` -- an unknown holding is never
    claimed to be drop-eligible -- and must not be listed under ``holdings``."""

    def test_nan_shares_is_never_reported_excluded(self, tmp_path, monkeypatch):
        import functools

        import rating.symbol_rating_store as rating_store_mod
        from rating.symbol_rating_store import SymbolRatingStore

        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 5)
        db_url = f"sqlite:///{tmp_path / 'rating_unknown_holding.db'}"
        store = SymbolRatingStore(db_url=db_url)
        for _ in range(5):
            store.record_ratings([
                {"symbol": s, "score": 20.0, "action_signal": "RISK REDUCE",
                 "tier": "BAD", "is_held": False}
                for s in ("UNK", "FLAT")
            ])
        monkeypatch.setattr(
            rating_store_mod, "SymbolRatingStore",
            functools.partial(SymbolRatingStore, db_url=db_url),
        )

        final_df = pd.DataFrame([
            {"Symbol": "UNK", "Action Signal": "HOLD", "Price": 10.0,
             "Robinhood Shares": float("nan")},
            {"Symbol": "FLAT", "Action Signal": "HOLD", "Price": 10.0,
             "Robinhood Shares": 0.0},
        ])
        mo._write_state_snapshot({"market_regime": "RISK ON"}, final_df, ["UNK", "FLAT"])
        snap = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))

        unk = _by_symbol(snap["signals"], "UNK")
        flat = _by_symbol(snap["signals"], "FLAT")
        assert unk["symbol_rating_consecutive_bad_cycles"] == 5
        assert unk["symbol_rating_excluded"] is False  # the bug: True
        assert flat["symbol_rating_excluded"] is True   # measured not held: still drop-eligible
        assert "UNK" not in snap["holdings"]            # unknown is not "held" either
