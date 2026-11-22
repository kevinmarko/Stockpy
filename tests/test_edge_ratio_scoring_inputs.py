"""tests/test_edge_ratio_scoring_inputs.py

The realized Edge Ratio that reaches scoring (signals/edge_garch.py, the
MetaLabeler) on both the paper pipeline and the advisory/live-queue path:

* ``evaluation_engine.scoring_edge_ratios`` -- mean MFE / mean MAE over a
  symbol's past closed trades, NaN (absent) below the minimum, side-aware,
  windowed, and lookahead-free (perturbation tests);
* ``pipeline.advisory_inputs.build_scoring_edge_ratio_map`` -- one
  closed-trades read per cycle through the sizing cache, ``{}`` on failure;
* ``engine.advisory._scoring_edge_ratio`` -- the advisory path's read of the
  map;
* end to end: with a seeded ledger both scoring paths score the same
  edge_garch contribution, and the "mathematical edge" half actually fires.
"""
from __future__ import annotations

import math
from typing import List, Tuple

import numpy as np
import pandas as pd
import pytest

from evaluation_engine import EvaluationEngine, scoring_edge_ratios


def _bars(n: int = 80, seed: int = 3, end: str = "2026-11-13") -> pd.DataFrame:
    rng = np.random.RandomState(seed)
    idx = pd.date_range(end=pd.Timestamp(end), periods=n, freq="B")
    close = 100.0 + np.cumsum(rng.normal(0.0, 1.0, n))
    return pd.DataFrame({
        "Open": close, "High": close + rng.uniform(0.2, 1.5, n),
        "Low": close - rng.uniform(0.2, 1.5, n), "Close": close,
        "Volume": 1e6,
    }, index=idx)


def _trades(rows: List[Tuple[str, str, str, float, str]]) -> pd.DataFrame:
    """rows: (symbol, side, entry_date, entry_price, exit_date or "")."""
    return pd.DataFrame([{
        "symbol": s, "side": side, "entry_ts": pd.Timestamp(e),
        "entry_price": px, "exit_ts": pd.Timestamp(x) if x else pd.NaT,
        "shares": 1.0, "strategy": "main_pipeline",
    } for s, side, e, px, x in rows])


def _oracle(bars: pd.DataFrame, trades: pd.DataFrame) -> float:
    """Independent expectation: the public per-trade calculate_edge_ratio,
    then mean MFE / mean MAE."""
    ee = EvaluationEngine()
    mfes, maes = [], []
    for rec in trades.to_dict("records"):
        res = ee.calculate_edge_ratio(bars, rec["entry_price"], rec["entry_ts"], rec["exit_ts"],
                                      side=rec["side"])
        mfes.append(res["MFE"])
        maes.append(res["MAE"])
    return float(np.mean(mfes) / np.mean(maes))


_THREE = [
    ("AAA", "long", "2026-09-01", 100.0, "2026-09-10"),
    ("AAA", "long", "2026-09-20", 101.0, "2026-10-02"),
    ("AAA", "long", "2026-10-10", 99.5, "2026-10-20"),
]


def test_mean_mfe_over_mean_mae_matches_the_per_trade_metric():
    bars = _bars()
    trades = _trades(_THREE)
    out = scoring_edge_ratios(trades, {"AAA": bars}, min_trades=3, lookback_trades=20)
    assert out["AAA"] == pytest.approx(_oracle(bars, trades), rel=1e-12)


def test_fewer_trades_than_the_minimum_is_absent_never_zero():
    bars = _bars()
    out = scoring_edge_ratios(_trades(_THREE[:2]), {"AAA": bars}, min_trades=3, lookback_trades=20)
    assert "AAA" not in out
    out = scoring_edge_ratios(_trades(_THREE[:2]), {"AAA": bars}, min_trades=2, lookback_trades=20)
    assert math.isfinite(out["AAA"])


def test_short_trades_use_the_short_excursion():
    bars = _bars()
    # Entries inside each hold's High/Low range, so both excursions are > 0.
    rows = [(s, "short", e, px, x) for (s, _side, e, _px, x), px in zip(_THREE, (97.0, 88.0, 88.0))]
    trades = _trades(rows)
    out = scoring_edge_ratios(trades, {"AAA": bars}, min_trades=3, lookback_trades=20)
    assert out["AAA"] == pytest.approx(_oracle(bars, trades), rel=1e-12)
    long_out = scoring_edge_ratios(_trades(_THREE), {"AAA": bars}, min_trades=3, lookback_trades=20)
    assert out["AAA"] != pytest.approx(long_out["AAA"])


def test_zero_mae_is_unmeasurable():
    bars = _bars()
    # Entry far below every Low: a long never moves against it -> MAE 0.
    rows = [(s, side, e, 1.0, x) for s, side, e, _px, x in _THREE]
    assert scoring_edge_ratios(_trades(rows), {"AAA": bars}, min_trades=3, lookback_trades=20) == {}


def test_open_trades_and_unknown_sides_do_not_count():
    bars = _bars()
    rows = _THREE[:2] + [
        ("AAA", "long", "2026-10-25", 100.0, ""),          # open
        ("AAA", "sideways", "2026-10-01", 100.0, "2026-10-05"),  # unknown side
    ]
    assert "AAA" not in scoring_edge_ratios(_trades(rows), {"AAA": bars}, min_trades=3, lookback_trades=20)


def test_lookback_keeps_the_most_recent_exits():
    bars = _bars()
    rows = [("AAA", "long", "2026-08-01", 98.0, "2026-08-10"),
            ("AAA", "long", "2026-08-12", 103.0, "2026-08-20")] + _THREE
    out = scoring_edge_ratios(_trades(rows), {"AAA": bars}, min_trades=3, lookback_trades=3)
    assert out["AAA"] == pytest.approx(_oracle(bars, _trades(_THREE)), rel=1e-12)


def test_symbols_are_matched_case_insensitively_and_keyed_by_the_bars_key():
    bars = _bars()
    rows = [("aaa ", side, e, px, x) for _s, side, e, px, x in _THREE]
    out = scoring_edge_ratios(_trades(rows), {"AAA": bars, "BBB": bars}, min_trades=3, lookback_trades=20)
    assert set(out) == {"AAA"}


@pytest.mark.parametrize("bad", [None, pd.DataFrame(), pd.DataFrame({"symbol": ["AAA"]})])
def test_bad_ledger_degrades_to_empty(bad):
    assert scoring_edge_ratios(bad, {"AAA": _bars()}, min_trades=1, lookback_trades=5) == {}


def test_bad_bars_for_one_symbol_leave_the_others():
    bars = _bars()
    rows = _THREE + [(("BBB",) + r[1:]) for r in _THREE]
    out = scoring_edge_ratios(_trades(rows), {"AAA": bars, "BBB": pd.DataFrame({"Close": [1.0]})},
                              min_trades=3, lookback_trades=20)
    assert set(out) == {"AAA"}


# ---------------------------------------------------------------------------
# Lookahead: mutate the future, the past is bit-identical
# ---------------------------------------------------------------------------

def test_perturbing_bars_after_the_last_exit_changes_nothing():
    bars = _bars()
    trades = _trades(_THREE)
    base = scoring_edge_ratios(trades, {"AAA": bars}, min_trades=3, lookback_trades=20)
    mutated = bars.copy()
    after = mutated.index > pd.Timestamp("2026-10-20")
    mutated.loc[after, ["High", "Low", "Close"]] *= np.array([10.0, 0.1, 5.0])
    out = scoring_edge_ratios(trades, {"AAA": mutated}, min_trades=3, lookback_trades=20)
    assert out == base  # bit-identical


def test_trades_exiting_after_the_last_bar_are_invisible():
    bars = _bars(end="2026-11-13")
    trades = _trades(_THREE)
    base = scoring_edge_ratios(trades, {"AAA": bars}, min_trades=3, lookback_trades=3)
    future = _trades(_THREE + [
        ("AAA", "long", "2026-11-10", 50.0, "2026-11-16"),   # exits after the last bar
        ("AAA", "long", "2026-11-17", 50.0, "2026-11-20"),   # entirely in the future
    ])
    out = scoring_edge_ratios(future, {"AAA": bars}, min_trades=3, lookback_trades=3)
    assert out == base
    # ...and a future trade alone never makes a symbol measured.
    only_future = _trades(_THREE[:2] + [("AAA", "long", "2026-11-10", 100.0, "2026-11-16")])
    assert scoring_edge_ratios(only_future, {"AAA": bars}, min_trades=3, lookback_trades=20) == {}


def test_truncating_history_at_an_earlier_as_of_ignores_later_trades():
    bars = _bars()
    trades = _trades(_THREE)
    early = bars[bars.index <= pd.Timestamp("2026-10-05")]
    out = scoring_edge_ratios(trades, {"AAA": early}, min_trades=2, lookback_trades=20)
    assert out["AAA"] == pytest.approx(_oracle(early, _trades(_THREE[:2])), rel=1e-12)


# ---------------------------------------------------------------------------
# The wrapper: one closed-trades read per cycle
# ---------------------------------------------------------------------------

class _CountingStore:
    def __init__(self, df: pd.DataFrame):
        self.df = df
        self.reads = 0

    def closed_trades_df(self) -> pd.DataFrame:
        self.reads += 1
        return self.df.copy()


def test_wrapper_reads_the_ledger_once_per_sizing_cycle():
    from pipeline.advisory_inputs import build_scoring_edge_ratio_map
    from sizing.kelly import cached_closed_trades, sizing_cycle_cache

    store = _CountingStore(_trades(_THREE))
    bars = {f"S{i}": _bars(seed=i) for i in range(10)}
    bars["AAA"] = _bars()
    with sizing_cycle_cache():
        cached_closed_trades(store)          # Kelly's read
        first = build_scoring_edge_ratio_map(bars, store)
        second = build_scoring_edge_ratio_map(bars, store)
    assert store.reads == 1
    assert first == second and set(first) == {"AAA"}


def test_wrapper_degrades_to_empty_on_a_failing_store():
    from pipeline.advisory_inputs import build_scoring_edge_ratio_map

    class _Broken:
        def closed_trades_df(self):
            raise RuntimeError("db down")

    assert build_scoring_edge_ratio_map({"AAA": _bars()}, _Broken()) == {}
    assert build_scoring_edge_ratio_map({"AAA": _bars()}, None) == {}
    assert build_scoring_edge_ratio_map({}, _CountingStore(_trades(_THREE))) == {}


def test_wrapper_uses_the_settings_thresholds(monkeypatch):
    from pipeline.advisory_inputs import build_scoring_edge_ratio_map
    from settings import settings

    store = _CountingStore(_trades(_THREE))
    monkeypatch.setattr(settings, "EDGE_RATIO_SCORING_MIN_TRADES", 4, raising=False)
    assert build_scoring_edge_ratio_map({"AAA": _bars()}, store) == {}
    monkeypatch.setattr(settings, "EDGE_RATIO_SCORING_MIN_TRADES", 3, raising=False)
    assert "AAA" in build_scoring_edge_ratio_map({"AAA": _bars()}, store)


# ---------------------------------------------------------------------------
# Advisory read of the map
# ---------------------------------------------------------------------------

def test_advisory_scoring_edge_ratio_reads_the_map():
    from engine.advisory import _scoring_edge_ratio

    extras = {"edge_ratio_scoring": {"AAA": 1.4, "BAD": float("inf")}}
    assert _scoring_edge_ratio(extras, "AAA") == 1.4
    assert math.isnan(_scoring_edge_ratio(extras, "ZZZ"))
    assert math.isnan(_scoring_edge_ratio(extras, "BAD"))
    assert math.isnan(_scoring_edge_ratio(extras, "AAA", True))   # synthetic bar
    assert math.isnan(_scoring_edge_ratio(None, "AAA"))
    assert math.isnan(_scoring_edge_ratio({"edge_ratio_scoring": [1.0]}, "AAA"))


# ---------------------------------------------------------------------------
# End to end: both scoring paths, a seeded ledger
# ---------------------------------------------------------------------------

def _seed(store, symbol: str, bars: pd.DataFrame, favourable: bool) -> None:
    """Three closed long trades: entered just above the window's low
    (favourable: big MFE, tiny MAE) or just below its high (the reverse)."""
    idx = bars.index
    for k in range(3):
        lo, hi = 200 + 20 * k, 200 + 20 * k + 10
        window = bars.iloc[lo:hi + 1]
        px = float(window["Low"].min()) * 1.002 if favourable else float(window["High"].max()) * 0.998
        tid = store.record_trade(symbol, "long", idx[lo].to_pydatetime(), px, 1.0, strategy="main_pipeline")
        store.close_trade(tid, idx[hi].to_pydatetime(), px)


def test_both_paths_score_the_same_realized_edge_and_it_fires():
    from scripts import scoring_parity_diff as spd
    from transactions_store import TransactionsStore

    inputs = spd.build_fixture_inputs("realistic")
    empty = spd.compute_paths(inputs, transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))

    store = TransactionsStore(db_url="sqlite:///:memory:")
    _seed(store, "UPT", inputs.bars["UPT"], favourable=True)
    _seed(store, "DNT", inputs.bars["DNT"], favourable=False)
    expected = scoring_edge_ratios(store.closed_trades_df(), inputs.bars, min_trades=3, lookback_trades=20)
    assert expected["UPT"] >= 1.2 and expected["DNT"] < 0.8
    report = spd.compute_paths(inputs, transactions_store=store)

    for sym in inputs.symbols:
        p, a = report["symbols"][sym]["pipeline"], report["symbols"][sym]["advisory"]
        assert p["scored"] and a["scored"], sym
        pe = p["modules"].get("edge_garch") or {}
        ae = a["modules"].get("edge_garch") or {}
        assert (ae.get("contribution") or 0.0) == pytest.approx(pe.get("contribution") or 0.0, abs=1e-9), sym
        assert a["score"] == pytest.approx(p["score"], abs=1e-9), sym

    for sym, tag, sign in (("UPT", "Strong Mathematical Edge", 1.0), ("DNT", "Negative Mathematical Edge", -1.0)):
        p = report["symbols"][sym]["pipeline"]["modules"]["edge_garch"]
        base = (empty["symbols"][sym]["pipeline"]["modules"].get("edge_garch") or {}).get("contribution") or 0.0
        assert tag in p["explanation"], p["explanation"]
        assert (p["contribution"] - base) * sign > 0, (sym, p["contribution"], base)

    # A symbol with no trades stays unmeasured (identical to the empty ledger).
    for sym in ("FLT", "MID", "UP2"):
        assert (report["symbols"][sym]["pipeline"]["modules"].get("edge_garch") or {}) == \
            (empty["symbols"][sym]["pipeline"]["modules"].get("edge_garch") or {})


def test_strategy_eval_writes_the_scored_value_before_display(monkeypatch):
    """StrategyEvalStep's eval_results carry the scored Edge Ratio, and the
    vectorized scoring frame saw it (the dashboard column is later
    overwritten by evaluate_portfolio's display value)."""
    import pipeline.production_steps as ps

    captured = {}
    orig = ps._build_scoring_inputs

    def _spy(dashboard_df, *a, **k):
        captured["edge"] = dict(zip(dashboard_df["Symbol"], dashboard_df["Edge Ratio"]))
        return orig(dashboard_df, *a, **k)

    monkeypatch.setattr(ps, "_build_scoring_inputs", _spy)
    from scripts import scoring_parity_diff as spd
    from transactions_store import TransactionsStore

    inputs = spd.build_fixture_inputs("realistic")
    store = TransactionsStore(db_url="sqlite:///:memory:")
    _seed(store, "UPT", inputs.bars["UPT"], favourable=True)
    expected = scoring_edge_ratios(store.closed_trades_df(), inputs.bars, min_trades=3, lookback_trades=20)
    with spd.read_only_mode(store):
        spd.run_pipeline_path(inputs, transactions_store=store)
    assert captured["edge"]["UPT"] == pytest.approx(expected["UPT"], rel=1e-12)
    assert all(math.isnan(v) for s, v in captured["edge"].items() if s != "UPT")


def test_meta_labeler_feature_whitelist_still_carries_edge_ratio():
    """The MetaLabeler sees the scored value at inference through the live
    row; the whitelist entry must stay."""
    from ml.meta_bootstrap import LIVE_ROW_FEATURE_WHITELIST

    assert "edge_ratio" in LIVE_ROW_FEATURE_WHITELIST

