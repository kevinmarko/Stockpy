"""The dollar-volume floor on the 100-name S&P backtests (signal replay, its
weighting trials, the paper rules, sector quality rank, the LightGBM ranker).

The long-list books are covered by ``test_validation_liquidity_floor.py``.
"""
from __future__ import annotations

import inspect
import types

import numpy as np
import pandas as pd
import pytest

import scripts.refresh_validations as rv
from validation import dynamic_weights_replay as dwr
from validation import paper_rules_replay as prr

LIQUID = ["AAA", "BBB", "CCC", "DDD"]
THIN = "THIN"
NAMES = LIQUID + [THIN]


def _volume(index, *, thin: float = 1_000.0) -> pd.DataFrame:
    """$5M a day for every name, ``thin`` dollars for THIN (60 lead sessions)."""
    early = pd.bdate_range(end=index[0] - pd.Timedelta(days=1), periods=60)
    frame = pd.DataFrame(5e6, index=early.append(pd.DatetimeIndex(index)), columns=NAMES)
    frame[THIN] = thin
    return frame


# ---------------------------------------------------------------------------
# Every backtest that picks from a long symbol list asks for volume
# ---------------------------------------------------------------------------
def test_every_long_list_backtest_takes_dollar_volume() -> None:
    missing = sorted(
        name
        for name, (adapter, _turnover, universe) in rv.STRATEGY_REGISTRY.items()
        if universe in rv._XSEC_BACKED_UNIVERSES
        and "dollar_volume" not in inspect.signature(adapter).parameters
    )
    assert missing == []


# ---------------------------------------------------------------------------
# Signal replay
# ---------------------------------------------------------------------------
def _score_panel(n: int = 320, *, thin_jump: float = 1.0) -> rv.SignalReplayPanel:
    idx = pd.bdate_range("2024-01-01", periods=n)
    rng = np.random.RandomState(5)
    closes = pd.DataFrame(
        100.0 * np.cumprod(1.0 + rng.normal(0.0, 0.01, (n, len(NAMES))), axis=0),
        index=idx, columns=NAMES,
    )
    closes.loc[idx[260]:, THIN] *= thin_jump
    scores = pd.DataFrame(dict(zip(NAMES, [60.0, 55.0, 45.0, 40.0, 90.0])), index=idx)
    return rv.SignalReplayPanel(
        common_index=idx, tickers=list(NAMES),
        spy_close=pd.Series(np.linspace(100.0, 200.0, n), index=idx),
        raw_scores=scores,
        returns={t: closes[t].pct_change() for t in NAMES},
        vol_proxy={}, macro_dtos={}, ohlcv={}, sectors={},
    )


def _blend_returns(monkeypatch: pytest.MonkeyPatch, volume: pd.DataFrame, jump: float) -> pd.Series:
    panel = _score_panel(thin_jump=jump)
    monkeypatch.setattr(rv, "_signal_replay_panel", lambda closes: panel)
    _, _, pre = rv._build_signal_replay_adapter(pd.DataFrame(), dollar_volume=volume)
    return pre["SignalReplay_TopHalf"]


def test_signal_replay_never_holds_a_thin_name(monkeypatch: pytest.MonkeyPatch) -> None:
    index = _score_panel().common_index
    thin = _volume(index)
    before = _blend_returns(monkeypatch, thin, 1.0)
    assert before.abs().sum() > 0.0
    pd.testing.assert_series_equal(before, _blend_returns(monkeypatch, thin, 7.0))
    # Control: the same top-scored name, once it trades enough, earns its jump.
    liquid = _volume(index, thin=5e6)
    assert not np.allclose(
        _blend_returns(monkeypatch, liquid, 7.0).to_numpy(),
        _blend_returns(monkeypatch, liquid, 1.0).to_numpy(),
    )


# ---------------------------------------------------------------------------
# Weighting trials: every trial book, static, dynamic and ablated
# ---------------------------------------------------------------------------
def test_weighting_trial_books_are_never_offered_a_thin_name(monkeypatch: pytest.MonkeyPatch) -> None:
    n = 260
    idx = pd.bdate_range("2023-01-02", periods=n)
    rng = np.random.RandomState(7)
    closes = pd.DataFrame(
        100.0 * np.cumprod(1.0 + rng.normal(0.0, 0.01, (n, len(NAMES))), axis=0),
        index=idx, columns=NAMES,
    )
    # The ablation trials zero or halve these modules, so the panel must carry them.
    weights = {"cross_sectional_momentum": 20.0, "relative_strength": 20.0, "rsi2": 20.0}
    raw = {m: pd.DataFrame(rng.uniform(-0.5, 0.5, closes.shape), index=idx, columns=NAMES) for m in weights}
    override = pd.DataFrame(np.nan, index=idx, columns=NAMES)
    valid = closes.notna()
    panel = rv.SignalReplayPanel(
        common_index=idx, tickers=list(NAMES),
        spy_close=pd.Series(np.linspace(100.0, 200.0, n), index=idx),
        raw_scores=dwr.combine_scores(raw, weights, valid=valid, override=override),
        returns={t: closes[t].pct_change() for t in NAMES},
        vol_proxy={}, macro_dtos={}, ohlcv={}, sectors={},
        module_raw=raw, module_weights=weights, score_override=override, close_valid=valid,
    )
    monkeypatch.setattr(rv, "_signal_replay_panel", lambda c: panel)
    offered = []
    real_book = dwr.top_half_book

    def _spy_book(score, rets, spy):
        offered.append(score)
        return real_book(score, rets, spy)

    monkeypatch.setattr(dwr, "top_half_book", _spy_book)
    out = rv._compute_weighting_family(closes, dollar_volume=_volume(idx))

    assert out is not None
    assert len(offered) == 2 + len(rv.WEIGHTING_ABLATION_TRIALS)
    for score in offered:
        assert score[THIN].isna().all()
        assert score[LIQUID].iloc[-1].notna().all()


def test_every_weighting_adapter_passes_its_volume_to_the_family(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def _fake(closes, *, dollar_volume=None):
        seen.append(dollar_volume)
        return None

    monkeypatch.setattr(rv, "_weighting_family", _fake)
    volume = pd.DataFrame({"AAA": [1.0]})
    for which in ("family", "static", "dynamic_ic", *rv.WEIGHTING_ABLATION_TRIALS):
        rv._build_weighting_adapter(which)(pd.DataFrame(), dollar_volume=volume)
    assert seen and all(v is volume for v in seen)


# ---------------------------------------------------------------------------
# Paper rules
# ---------------------------------------------------------------------------
SIZING = dict(vol_target=0.20, max_leverage=1.0, max_position_weight=0.2, max_portfolio_gross=1.0)


class _ZeroCost:
    def calculate_cost(self, side, shares, price, order_type="market", market_cap=None):
        return {"total_dollars": 0.0}


def _market(scores: dict, eligible=None, n: int = 6) -> prr.ReplayMarket:
    idx = pd.bdate_range("2024-01-01", periods=n)
    tick = list(scores)
    flat = pd.DataFrame(100.0, index=idx, columns=tick)
    return prr.ReplayMarket(
        scores=pd.DataFrame(scores, index=idx, dtype=float), open=flat, close=flat,
        vol=pd.DataFrame(0.5, index=idx, columns=tick),
        atr=pd.DataFrame(1.0, index=idx, columns=tick),
        sectors={t: "Tech" for t in tick},
        eligible=None if eligible is None else pd.DataFrame(eligible, index=idx),
    )


def _sim(market: prr.ReplayMarket) -> prr.SimResult:
    idx = market.scores.index
    regime = prr.RegimeInputs(
        multiplier=pd.Series(1.0, index=idx), block=pd.Series(False, index=idx),
        kill=pd.Series(False, index=idx),
    )
    return prr.simulate_paper_rules(market, regime, prr.VARIANTS["NONE"], cost_model=_ZeroCost(), **SIZING)


def test_replay_opens_nothing_in_a_thin_name() -> None:
    sim = _sim(_market({"AAA": [80.0] * 6, THIN: [90.0] * 6},
                       eligible={"AAA": [True] * 6, THIN: [False] * 6}))
    assert sim.daily["n_positions"].tolist() == [0, 1, 1, 1, 1, 1]
    assert sim.counters["skipped_thin"] > 0
    assert [p["symbol"] for p in sim.open_at_end] == ["AAA"]


def test_replay_keeps_a_position_whose_volume_dries_up_later() -> None:
    """The floor limits new buys; the exit rules are the live pipeline's own."""
    sim = _sim(_market({"AAA": [80.0] * 6}, eligible={"AAA": [True, True, False, False, False, False]}))
    assert sim.daily["n_positions"].tolist() == [0, 1, 1, 1, 1, 1]
    assert sim.counters["exits_risk_reduce"] == 0 and not sim.trades


def test_replay_fails_closed_on_a_name_with_no_eligibility_column() -> None:
    sim = _sim(_market({"AAA": [80.0] * 6, "BBB": [80.0] * 6}, eligible={"AAA": [True] * 6}))
    assert [p["symbol"] for p in sim.open_at_end] == ["AAA"]


def test_replay_is_unchanged_without_an_eligibility_frame() -> None:
    scores = {"AAA": [80.0, 80.0, 20.0, 80.0, 80.0, 80.0], "BBB": [60.0] * 6}
    plain = _sim(_market(scores))
    all_true = _sim(_market(scores, eligible={t: [True] * 6 for t in scores}))
    pd.testing.assert_frame_equal(plain.daily, all_true.daily, check_exact=True)
    assert plain.trades == all_true.trades


def test_family_builder_hands_every_variant_the_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    import validation.pit_hmm_regime as pit_mod

    full = pd.bdate_range("2023-01-02", periods=60)
    closes = pd.DataFrame(100.0, index=full, columns=["SPY", "AAA", THIN])
    dates = full[30:]
    tickers = ["AAA", THIN]
    panel = types.SimpleNamespace(
        raw_scores=pd.DataFrame(60.0, index=dates, columns=tickers), tickers=tickers,
        ohlcv={}, vol_proxy={t: pd.Series(0.3, index=full) for t in tickers},
        sectors={t: "Tech" for t in tickers}, macro_dtos={}, common_index=full,
        returns={t: closes[t].pct_change() for t in tickers},
    )
    seen = []

    def _capture(market, regime, spec, **kw):
        seen.append(market)
        raise RuntimeError("captured")

    idx = dates
    regime = prr.RegimeInputs(multiplier=pd.Series(1.0, index=idx),
                              block=pd.Series(False, index=idx), kill=pd.Series(False, index=idx))
    monkeypatch.setattr(rv, "_signal_replay_panel", lambda c: panel)
    monkeypatch.setattr(pit_mod, "load_macro_from_store", lambda *a, **k: {})
    monkeypatch.setattr(pit_mod, "build_pit_hmm_series",
                        lambda *a, **k: pd.DataFrame({"status": pd.Series(dtype=object)}))
    monkeypatch.setattr(prr, "select_calibration_cell",
                        lambda *a, **k: {"selected": None, "reason": "no_monotone_cell"})
    monkeypatch.setattr(prr, "regime_inputs", lambda *a, **k: regime)
    monkeypatch.setattr(prr, "simulate_paper_rules", _capture)

    rv._compute_paper_rules_family(closes, cache=False, dollar_volume=_volume(full)[["AAA", THIN]])

    assert seen
    for market in seen:
        assert market.eligible["AAA"].all() and not market.eligible[THIN].any()
        assert market.eligible.index.equals(dates)


def test_every_paper_rules_adapter_passes_its_volume_to_the_family(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def _fake(closes, *, cache=True, dollar_volume=None):
        seen.append(dollar_volume)
        return None

    monkeypatch.setattr(rv, "_paper_rules_family", _fake)
    volume = pd.DataFrame({"AAA": [1.0]})
    for key in (None, *prr.VARIANTS):
        rv._build_paper_rules_adapter(key)(pd.DataFrame(), dollar_volume=volume)
    assert seen and all(v is volume for v in seen)


# ---------------------------------------------------------------------------
# Sector quality rank
# ---------------------------------------------------------------------------
def test_sector_rank_book_never_holds_a_thin_name(monkeypatch: pytest.MonkeyPatch) -> None:
    idx = pd.bdate_range("2024-01-01", periods=120)
    rng = np.random.RandomState(2)
    closes = pd.DataFrame(
        100.0 * np.cumprod(1.0 + rng.normal(0.0, 0.01, (len(idx), len(NAMES))), axis=0),
        index=idx, columns=NAMES,
    )
    # THIN has the best quality facts, so only the floor can keep it out.
    quality = dict(zip(NAMES, [(1.0, 1.0), (2.0, 2.0), (3.0, 3.0), (4.0, 4.0), (9.0, 9.0)]))
    monkeypatch.setattr(rv, "_capped_universe", lambda: list(NAMES))
    monkeypatch.setattr(rv, "_load_ticker_sectors", lambda: {t: "Technology" for t in NAMES})
    monkeypatch.setattr(
        rv, "_fetch_sneqr_quality_facts",
        lambda t: pd.DataFrame({"accrual_ratio": [quality[t][0]], "gross_profitability": [quality[t][1]]},
                               index=[pd.Timestamp("2023-01-02")]),
    )

    def _book(frame: pd.DataFrame, volume: pd.DataFrame) -> pd.Series:
        X, _y, (strategy_fn, _t1) = rv._build_sector_quality_rank_adapter(frame, {}, dollar_volume=volume)
        return strategy_fn(X, _y, X, _y)[0]["test_returns"]

    jumped = closes.copy()
    jumped.loc[idx[60]:, THIN] *= 7.0
    before = _book(closes, _volume(idx))
    assert before.abs().sum() > 0.0
    pd.testing.assert_series_equal(before, _book(jumped, _volume(idx)))
    liquid = _volume(idx, thin=5e6)
    assert not np.allclose(_book(jumped, liquid).to_numpy(), _book(closes, liquid).to_numpy())


# ---------------------------------------------------------------------------
# LightGBM ranker
# ---------------------------------------------------------------------------
class _FakeRanker:
    """Predicts the row's own feature, so THIN is always the top long."""

    def __init__(self, **_kw):
        self._model = None

    def train(self, X, y, **_kw):
        self._model = object()

    def predict(self, X):
        return X.iloc[:, 0].to_numpy(dtype=float)


def test_ranker_books_never_include_a_thin_name(monkeypatch: pytest.MonkeyPatch) -> None:
    import ml.feature_engineering as fe
    import ml.lgbm_ranker
    import ml.training_data

    days = pd.bdate_range("2024-01-01", periods=200)
    closes = pd.DataFrame(100.0, index=days, columns=NAMES)
    panel_dates = days[::5]
    index = pd.MultiIndex.from_product([panel_dates, NAMES], names=["date", "ticker"])
    feature = fe.FEATURE_COLUMNS[0]
    score = {"AAA": 1.0, "BBB": 2.0, "CCC": 3.0, "DDD": 4.0, THIN: 9.0}
    X_panel = pd.DataFrame({feature: [score[t] for _, t in index]}, index=index)
    y_panel = pd.Series(0.5, index=index)
    t1 = pd.Series(index.get_level_values(0) + pd.Timedelta(days=30), index=index)

    def _fwd(history, dates, horizon_days):
        frame = pd.DataFrame(0.01, index=pd.DatetimeIndex(dates), columns=NAMES)
        frame[THIN] = thin_return
        return frame

    monkeypatch.setattr(rv, "_xsec_universe_capped", lambda: list(NAMES))
    monkeypatch.setattr(ml.training_data, "build_training_panel",
                        lambda *a, **k: (X_panel.copy(), y_panel.copy(), t1.copy(), {}))
    monkeypatch.setattr(fe, "build_forward_returns", _fwd)
    monkeypatch.setattr(ml.lgbm_ranker, "LGBMCrossSectionalRanker", _FakeRanker)

    def _test_returns(volume: pd.DataFrame) -> pd.Series:
        X, y, (strategy_fn, _t1) = rv._build_lgbm_ranker_adapter(closes, dollar_volume=volume)
        return strategy_fn(X, y, X, y)[0]["test_returns"]

    thin_return = 0.02
    before = _test_returns(_volume(days))
    thin_return = 5.0
    pd.testing.assert_series_equal(before, _test_returns(_volume(days)))
    # Control: with volume behind it, THIN is the top long and its return counts.
    assert _test_returns(_volume(days, thin=5e6)).max() > before.max() + 1.0
