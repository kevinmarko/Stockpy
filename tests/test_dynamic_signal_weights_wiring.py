"""Dynamic signal weights: wiring into scoring, snapshot, Pilots, paper context.

* off and shadow give byte-identical Score / Action Signal / Score_Components
  to the pre-change formula (``resolve_regime_weights`` over
  ``settings.SIGNAL_WEIGHTS``) on a fixture cycle, even with a non-trivial
  state file present;
* on: Score_Components sums to the score, a failed-gate module's weight
  drops, macro_regime stays pinned, and both aggregator paths agree;
* the snapshot records ``signal_weights_used`` / ``dynamic_signal_weights``;
* the Pilots back-out divides by the recorded weights;
* StrategyEvalStep's panel write is skipped on synthetic / fallback cycles;
* the paper entry context carries the mode.
"""
from __future__ import annotations

import json
import math
from datetime import date, datetime
from types import SimpleNamespace
from typing import List

import pandas as pd
import pytest

from dto_models import FundamentalDataDTO, MacroEconomicDTO, MarketBarDTO
from settings import settings
from signals import dynamic_weights as dw
from signals.aggregator import SignalAggregator, resolve_regime_weights
from signals.base import SignalContext, SignalModule, SignalOutput
from signals.registry import SignalRegistry

MACRO = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0)

# Five fixture "tickers" with different technical profiles (all real modules).
_TICKERS = [
    dict(sym="AAA", price=100.0, fc=104.0, ts=70.0, macd=(1.2, 0.8), aroon=60.0, rsi=55.0, rs=0.05,
         garch=0.22, roc12=0.18, sma200=90.0, rsi2=40.0, sma5=99.0, roc6=0.08),
    dict(sym="BBB", price=50.0, fc=47.0, ts=30.0, macd=(-0.5, 0.1), aroon=-40.0, rsi=28.0, rs=-0.04,
         garch=0.35, roc12=-0.12, sma200=55.0, rsi2=8.0, sma5=51.0, roc6=-0.05),
    dict(sym="CCC", price=20.0, fc=20.5, ts=55.0, macd=(0.1, 0.1), aroon=10.0, rsi=72.0, rs=0.0,
         garch=0.18, roc12=0.02, sma200=19.0, rsi2=90.0, sma5=19.8, roc6=0.01),
    dict(sym="DDD", price=300.0, fc=330.0, ts=85.0, macd=(4.0, 2.0), aroon=90.0, rsi=65.0, rs=0.12,
         garch=0.28, roc12=0.40, sma200=250.0, rsi2=60.0, sma5=295.0, roc6=0.2),
    dict(sym="EEE", price=12.0, fc=11.0, ts=20.0, macd=(-0.3, -0.1), aroon=-80.0, rsi=35.0, rs=-0.1,
         garch=0.5, roc12=-0.3, sma200=15.0, rsi2=20.0, sma5=12.5, roc6=-0.15),
]


def _fund(sym: str) -> FundamentalDataDTO:
    return FundamentalDataDTO(ticker=sym, pe_ratio=15.0, pb_ratio=1.5, dividend_yield=0.02,
                              book_value=20.0, eps_trailing=3.0, dividend_growth_rate=0.03,
                              payout_ratio=0.4, sector="Technology", company_name=sym)


def _evaluate_all() -> dict:
    from strategy_engine import StrategyEngine
    from transactions_store import TransactionsStore

    se = StrategyEngine(transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))
    out = {}
    for t in _TICKERS:
        res = se.evaluate_security(
            bar=MarketBarDTO(datetime(2026, 11, 18), t["sym"], t["price"], t["price"], t["price"], t["price"], 1_000_000),
            fundamentals=_fund(t["sym"]), macro=MACRO, forecast_price=t["fc"], trend_strength=t["ts"],
            macd_line=t["macd"][0], macd_signal=t["macd"][1], aroon_osc=t["aroon"], rsi=t["rsi"],
            relative_strength=t["rs"], garch_vol=t["garch"], roc_12m=t["roc12"], sma_200=t["sma200"],
            rsi_2=t["rsi2"], sma_5=t["sma5"], roc_6m=t["roc6"],
        )
        out[t["sym"]] = {k: res[k] for k in ("Score", "Action Signal", "Score_Components")}
    return out


def _write_state(multipliers: dict, *, status="ok", good="2026-11-18"):
    payload = {"version": 1, "computed_for": good, "status": status, "last_good_for": good,
               "multipliers": multipliers, "modules": []}
    (settings.OUTPUT_DIR / dw.STATE_FILENAME).write_text(json.dumps(payload))


@pytest.fixture()
def _iso(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {})
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])
    monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", False, raising=False)
    monkeypatch.setattr(dw, "_et_date", lambda now: date(2026, 11, 18))
    dw._STATE_CACHE.update(key=None, state=None)
    yield
    dw._STATE_CACHE.update(key=None, state=None)


FAILED_GATE = {"rsi_extremes": 0.5, "cross_sectional_momentum": 0.5, "macd_momentum": 0.625,
               "aroon_trend": 0.625, "graham_value": 0.5, "macro_regime": 0.3}


def _kwargs(t):
    return dict(
        forecast_price=t["fc"], trend_strength=t["ts"], macd_line=t["macd"][0], macd_signal=t["macd"][1],
        aroon_osc=t["aroon"], rsi=t["rsi"], relative_strength=t["rs"], garch_vol=t["garch"],
        roc_12m=t["roc12"], sma_200=t["sma200"], rsi_2=t["rsi2"], sma_5=t["sma5"], roc_6m=t["roc6"],
    )


def _bar(t):
    return MarketBarDTO(datetime(2026, 11, 18), t["sym"], t["price"], t["price"], t["price"], t["price"], 1_000_000)


def _hand(outputs, aroon):
    """Hand-computed pre-change score: 50 + sum(score x w) over enabled,
    regime-active modules with a finite score, w from the OLD formula
    resolve_regime_weights(regime, REGIME_SIGNAL_WEIGHTS, SIGNAL_WEIGHTS)."""
    from signals import global_registry

    w = resolve_regime_weights(MACRO.market_regime, settings.REGIME_SIGNAL_WEIGHTS, settings.SIGNAL_WEIGHTS)
    total, comps = 50.0, {}
    for name, out in outputs.items():
        if name in settings.DISABLED_SIGNAL_MODULES:
            continue
        if not global_registry.get(name).is_active_in_regime(MACRO):
            continue
        sc = out.score
        if sc is None or not math.isfinite(float(sc)):
            continue
        c = float(sc) * float(w.get(name, 0.0))
        comps[name] = c
        total += c
    score = int(round(max(0.0, min(100.0, total))))
    if score >= 75:
        sig = "BUY" if (aroon is not None and abs(aroon) < 50) else "STRONG BUY"
    elif score >= 55:
        sig = "BUY"
    elif score >= 35:
        sig = "HOLD"
    else:
        sig = "RISK REDUCE"
    if getattr(MACRO, "killSwitch", False) and sig in ("STRONG BUY", "BUY"):
        sig = "HOLD"
    return {"Score": score, "Action Signal": sig, "Score_Components": comps}


def _expected_per_ticker():
    from signals import global_registry
    from strategy_engine import StrategyEngine

    out = {}
    for t in _TICKERS:
        row = StrategyEngine.build_signal_row(_bar(t), _fund(t["sym"]), **_kwargs(t))
        ctx = SignalContext(bar=_bar(t), fundamentals=_fund(t["sym"]), macro=MACRO)
        out[t["sym"]] = _hand(global_registry.compute_all(row, ctx), t["aroon"])
    return out


def _vectorized_path():
    """StrategyEvalStep's shape: one batch aggregate_vectorized, then
    evaluate_security(precomputed_signal_tuple=..., signal_weights=...)."""
    from signals import global_registry
    from strategy_engine import StrategyEngine
    from transactions_store import TransactionsStore

    rows = {t["sym"]: StrategyEngine.build_signal_row(_bar(t), _fund(t["sym"]), **_kwargs(t)) for t in _TICKERS}
    vec_df = pd.DataFrame.from_records([r.to_dict() for r in rows.values()], index=list(rows))
    # As production's _build_scoring_inputs does: an unmeasured (None) number is NaN.
    vec_df = vec_df.apply(
        lambda c: pd.to_numeric(c) if c.map(lambda v: v is None or isinstance(v, (int, float))).all() else c
    )
    ctx = SignalContext(bar=_bar(_TICKERS[0]), fundamentals=FundamentalDataDTO.unavailable("DUMMY"), macro=MACRO)
    agg = SignalAggregator(global_registry)
    vec = agg.aggregate_vectorized(vec_df, ctx)
    se = StrategyEngine(transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))
    got, expected = {}, {}
    for t in _TICKERS:
        res = se.evaluate_security(bar=_bar(t), fundamentals=_fund(t["sym"]), macro=MACRO, **_kwargs(t),
                                   precomputed_signal_tuple=vec[t["sym"]],
                                   signal_weights=agg.last_effective_weights)
        got[t["sym"]] = {k: res[k] for k in ("Score", "Action Signal", "Score_Components")}
        expected[t["sym"]] = _hand(vec[t["sym"]][4], t["aroon"])
    return got, expected


# ---------------------------------------------------------------------------
# off / shadow: byte-identical to a HAND-COMPUTED pre-change baseline
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("config", ["flat", "regime_override_and_disabled"])
def test_off_and_shadow_byte_identical_to_hand_computed_main(_iso, monkeypatch, config):
    if config == "regime_override_and_disabled":
        monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS",
                            {MACRO.market_regime: {"rsi_extremes": 30.0, "timeseries_momentum": 5.0}})
        monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", ["graham_value"])
    _write_state(FAILED_GATE)  # a real, non-trivial vector is on disk
    expected = _expected_per_ticker()
    assert any(v["Score_Components"] for v in expected.values())
    for mode in ("off", "shadow"):
        monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", mode)
        got = _evaluate_all()
        assert json.dumps(got, sort_keys=True) == json.dumps(expected, sort_keys=True), mode
        vec_got, vec_expected = _vectorized_path()
        assert json.dumps(vec_got, sort_keys=True) == json.dumps(vec_expected, sort_keys=True), mode
        assert any(v["Score_Components"] for v in vec_expected.values())
    if config == "regime_override_and_disabled":
        assert all("graham_value" not in v["Score_Components"] for v in expected.values())


# ---------------------------------------------------------------------------
# on
# ---------------------------------------------------------------------------
def test_on_mode_components_sum_to_score_and_failed_modules_drop(_iso, monkeypatch):
    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", "shadow")
    shadow = _evaluate_all()
    _write_state(FAILED_GATE)
    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", "on")
    on = _evaluate_all()
    for sym, res in on.items():
        comps = res["Score_Components"]
        total = 50.0 + sum(comps.values())
        assert res["Score"] == int(round(max(0.0, min(100.0, total))))
        for module, c in comps.items():
            base_c = shadow[sym]["Score_Components"].get(module)
            if base_c is None or abs(base_c) < 1e-12:
                continue
            ratio = c / base_c
            if module == "macro_regime":
                assert ratio == pytest.approx(1.0)  # pinned even though the state says 0.3
            else:
                assert ratio == pytest.approx(FAILED_GATE.get(module, 1.0))
    assert any(
        abs(on[s]["Score_Components"].get("rsi_extremes", 0.0)) < abs(shadow[s]["Score_Components"].get("rsi_extremes", 0.0))
        for s in on
    )


def test_on_mode_with_unavailable_state_is_static_weights(_iso, monkeypatch):
    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", "shadow")
    shadow = _evaluate_all()
    _write_state(FAILED_GATE, status="unavailable")
    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", "on")
    assert _evaluate_all() == shadow
    _write_state(FAILED_GATE, good="2026-11-10")  # older than 3 trading days
    dw._STATE_CACHE.update(key=None, state=None)
    assert _evaluate_all() == shadow


class _Const(SignalModule):
    required_features: List[str] = []

    def __init__(self, name, scores):
        self.name = name
        self._scores = scores

    def compute(self, row, context):
        return SignalOutput(score=self._scores[row.get("Symbol")], confidence=1.0, explanation="")


def _ctx():
    bar = MarketBarDTO(datetime(2026, 11, 18), "T", 1.0, 1.0, 1.0, 1.0, 1)
    return SignalContext(bar=bar, fundamentals=FundamentalDataDTO.unavailable("T"), macro=MACRO)


def test_vectorized_and_row_paths_apply_the_same_on_vector(_iso, monkeypatch):
    reg = SignalRegistry()
    reg.register(_Const("good", {"X": 0.5, "Y": -0.2}))
    reg.register(_Const("bad", {"X": 0.8, "Y": 0.4}))
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {"good": 10.0, "bad": 20.0})
    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", "on")
    _write_state({"good": 1.1, "bad": 0.5})
    agg = SignalAggregator(reg)
    uni = pd.DataFrame({"Symbol": ["X", "Y"]}, index=["X", "Y"])
    vec = agg.aggregate_vectorized(uni, _ctx())
    assert agg.last_effective_weights == pytest.approx({"good": 11.0, "bad": 10.0})
    assert vec["X"][0] == pytest.approx(50 + 0.5 * 11 + 0.8 * 10)
    row_score = agg.aggregate(uni.loc["Y"], _ctx())[0]
    assert row_score == pytest.approx(vec["Y"][0])
    # Explicit weights (unit-test path) are never multiplied.
    explicit = SignalAggregator(reg, weights={"good": 10.0, "bad": 20.0})
    assert explicit.aggregate_vectorized(uni, _ctx())["X"][0] == pytest.approx(50 + 5 + 16)


def test_resolver_failure_falls_back_to_regime_weights(_iso, monkeypatch):
    reg = SignalRegistry()
    reg.register(_Const("good", {"X": 0.5}))
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {"good": 10.0})

    def boom(*a, **k):
        raise RuntimeError("resolver broken")

    monkeypatch.setattr(dw, "resolve_effective_weights", boom)
    agg = SignalAggregator(reg)
    assert agg.aggregate_vectorized(pd.DataFrame({"Symbol": ["X"]}, index=["X"]), _ctx())["X"][0] == 55.0


# ---------------------------------------------------------------------------
# Snapshot fields
# ---------------------------------------------------------------------------
def test_snapshot_records_weights_used_and_decision(_iso, monkeypatch, tmp_path):
    import main_orchestrator as mo

    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'r.db'}")
    df = pd.DataFrame([{"Symbol": "AAPL", "Action Signal": "BUY", "Price": 1.0}])
    block = {"mode": "shadow", "status": "ok", "modules": [{"module": "rsi_extremes", "multiplier": 0.5}]}
    mo._write_state_snapshot({}, df, ["AAPL"], signal_weights_used={"rsi_extremes": 20.0},
                             dynamic_signal_weights=block)
    snap = json.loads((tmp_path / "state_snapshot.json").read_text())
    assert snap["signal_weights_used"] == {"rsi_extremes": 20.0}
    assert snap["dynamic_signal_weights"] == block
    mo._write_state_snapshot({}, df, ["AAPL"])
    snap = json.loads((tmp_path / "state_snapshot.json").read_text())
    assert snap["signal_weights_used"] is None and snap["dynamic_signal_weights"] is None


# ---------------------------------------------------------------------------
# Pilots back-out
# ---------------------------------------------------------------------------
def test_pilots_back_out_uses_recorded_weights(monkeypatch):
    from pilots.catalog import Pilot
    from pilots.scoring import _effective_signal_weights, _snapshot_signal_weights, pilot_holdings

    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {})
    raw = {"AAA": {"rsi_extremes": 0.6, "timeseries_momentum": 0.4},
           "BBB": {"rsi_extremes": -0.2, "timeseries_momentum": 0.9}}
    static = dict(settings.SIGNAL_WEIGHTS)
    applied = dict(static, rsi_extremes=static["rsi_extremes"] * 0.5)

    def snap(weights, record):
        s = {"market_regime": "NEUTRAL", "signals": [
            {"symbol": sym, "price": 10.0, "action": "BUY",
             "score_components": {m: r * weights[m] for m, r in mods.items()}}
            for sym, mods in raw.items()]}
        if record:
            s["signal_weights_used"] = weights
        return s

    pilot = Pilot(id="p", name="p", category="x", description="",
                  weights={"rsi_extremes": 1.0, "timeseries_momentum": 1.0})
    legacy = {h["symbol"]: h["score"] for h in pilot_holdings(pilot, snap(static, record=False))}
    recorded = {h["symbol"]: h["score"] for h in pilot_holdings(pilot, snap(applied, record=True))}
    assert recorded == pytest.approx(legacy)  # same raw scores recovered
    assert _snapshot_signal_weights({"market_regime": "NEUTRAL"}) == _effective_signal_weights("NEUTRAL")
    assert _snapshot_signal_weights({"signal_weights_used": {"a": "x"}, "market_regime": ""}) == _effective_signal_weights("")


# ---------------------------------------------------------------------------
# StrategyEvalStep publish / panel write
# ---------------------------------------------------------------------------
def _fake_ctx():
    return SimpleNamespace(context_extras={}, dashboard_df=pd.DataFrame({"Symbol": ["X"]}),
                           macro_dto=MACRO)


def _vec_results():
    out = {"rsi_extremes": SignalOutput(score=0.4, confidence=1.0, explanation=""),
           "broken": SignalOutput(score=float("nan"), confidence=0.0, explanation="")}
    return {"X": (55.0, [], [], [], out, 1.0)}


def test_publish_writes_panel_on_vectorized_real_cycle(_iso, monkeypatch):
    from data.signal_score_panel_store import SignalScorePanelStore
    from pipeline import production_steps as ps

    monkeypatch.setattr(dw, "is_trading_day", lambda d: True)
    ctx = _fake_ctx()
    agg = SimpleNamespace(last_effective_weights={"rsi_extremes": 20.0, "x": float("nan")})
    ps._publish_dynamic_signal_weights(ctx, agg, {"mode": "shadow"}, vectorized_results=_vec_results(),
                                       write_panel=True)
    assert ctx.context_extras["signal_weights_used"] == {"rsi_extremes": 20.0}
    assert ctx.dashboard_df.attrs["dynamic_signal_weights"] == {"mode": "shadow"}
    panel = SignalScorePanelStore().read_panel()
    assert list(panel["module"]) == ["rsi_extremes"]  # NaN score: no row, never 0
    assert panel["raw_score"].iloc[0] == 0.4


def test_publish_leaves_skipped_pre_compute_modules_out_of_panel(_iso, monkeypatch):
    """A module whose pre_compute the registry skipped (operator-disabled) has
    only neutral placeholder outputs: no panel row, never a fabricated 0.0."""
    from data.signal_score_panel_store import SignalScorePanelStore
    from pipeline import production_steps as ps
    from signals.registry import global_registry

    monkeypatch.setattr(dw, "is_trading_day", lambda d: True)
    monkeypatch.setattr(global_registry, "last_pre_compute_skipped", frozenset({"news_catalyst"}))
    out = {"rsi_extremes": SignalOutput(score=0.4, confidence=1.0, explanation=""),
           "news_catalyst": SignalOutput(score=0.0, confidence=0.0, explanation="")}
    ps._publish_dynamic_signal_weights(_fake_ctx(), SimpleNamespace(last_effective_weights=None), None,
                                       vectorized_results={"X": (55.0, [], [], [], out, 1.0)},
                                       write_panel=True)
    assert list(SignalScorePanelStore().read_panel()["module"]) == ["rsi_extremes"]


def test_publish_skips_panel_on_synthetic_or_fallback(_iso, monkeypatch):
    from data.signal_score_panel_store import SignalScorePanelStore
    from pipeline import production_steps as ps

    monkeypatch.setattr(dw, "is_trading_day", lambda d: True)
    ps._publish_dynamic_signal_weights(_fake_ctx(), SimpleNamespace(last_effective_weights=None), None,
                                       vectorized_results=_vec_results(), write_panel=False)
    ps._publish_dynamic_signal_weights(_fake_ctx(), SimpleNamespace(last_effective_weights=None), None,
                                       vectorized_results={}, write_panel=True)
    assert SignalScorePanelStore().read_panel().empty


def test_panel_store_first_write_of_day_wins(tmp_path):
    from data.signal_score_panel_store import SignalScorePanelStore

    store = SignalScorePanelStore(f"sqlite:///{tmp_path / 'p.db'}")
    assert store.write_day("2026-11-18", [("aaa", "m", 0.1), ("BBB", "m", float("nan"))]) == 1
    assert store.write_day("2026-11-18", [("AAA", "m", 0.9), ("CCC", "m", 0.2)]) == 1
    panel = store.read_panel()
    assert dict(zip(panel["symbol"], panel["raw_score"])) == {"AAA": 0.1, "CCC": 0.2}
    assert store.has_day("2026-11-18") and not store.has_day("2026-11-19")


def test_readonly_missing_table_is_empty_panel_not_failure(tmp_path):
    import sqlite3

    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()
    monkey_url = f"sqlite:///{db}"
    import data.signal_score_panel_store as ssp

    orig = ssp.resolve_database_url
    ssp.resolve_database_url = lambda: monkey_url
    try:
        out = dw._default_panel_loader(date(2026, 1, 1), date(2026, 11, 18), ["m"])
    finally:
        ssp.resolve_database_url = orig
    assert out.empty


# ---------------------------------------------------------------------------
# Paper entry context, preflight
# ---------------------------------------------------------------------------
def test_entry_context_carries_mode_and_applied_map(_iso, monkeypatch):
    from execution.trade_context import build_entry_context

    row = {"Score": 80, "Action Signal": "BUY", "Macro Status": "NEUTRAL"}
    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", "shadow")
    ctx = build_entry_context(row, sizing_source="kelly", effective_weight=0.05, equity=1000.0, price=10.0)
    ind = json.loads(ctx["key_indicators_json"])
    assert ind["signal_weights_mode"] == "shadow"
    assert ind["signal_weight_multipliers_applied"] is None
    _write_state({"rsi_extremes": 0.5})
    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", "on")
    ind = json.loads(build_entry_context(row, sizing_source="kelly", effective_weight=0.05,
                                         equity=1000.0, price=10.0)["key_indicators_json"])
    assert ind["signal_weights_mode"] == "on"
    assert ind["signal_weight_multipliers_applied"]["rsi_extremes"] == 0.5
    assert ind["signal_weight_multipliers_applied"]["macro_regime"] == 1.0


def test_preflight_warns_only_when_on_and_stale_or_unavailable(_iso, monkeypatch):
    from scripts.preflight_check import check_dynamic_signal_weights

    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", "shadow")
    r = check_dynamic_signal_weights()
    assert r.passed and not r.warning
    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", "on")
    r = check_dynamic_signal_weights()
    assert r.passed and r.warning and "no usable" in r.reason
    _write_state({"a": 0.5}, status="stale")
    r = check_dynamic_signal_weights()
    assert r.passed and r.warning and "STALE" in r.reason
    _write_state({"a": 0.5}, status="ok")
    r = check_dynamic_signal_weights()
    assert r.passed and not r.warning


def test_preflight_warns_when_window_over_horizon_cannot_mature(_iso, monkeypatch):
    from scripts.preflight_check import check_dynamic_signal_weights

    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", "shadow")
    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_IC_WINDOW_DAYS", 50)
    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS", 10)
    r = check_dynamic_signal_weights()
    assert r.passed and r.warning and "can never mature" in r.reason
    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", "off")
    assert not check_dynamic_signal_weights().warning


def test_mode_is_an_enum_on_the_feature_flags_screen_not_a_switch():
    """DANGEROUS_KEYS members join the Feature Flags registry automatically;
    the str mode must be served as an enum, or a boolean write would turn it
    into "True"/"False" (which the validator then collapses to off)."""
    import api.pilots_api as pa

    assert pa._FEATURE_FLAGS_INDEX["DYNAMIC_SIGNAL_WEIGHTS_MODE"] == (
        "enum", {"options": ["off", "shadow", "on"]},
    )
