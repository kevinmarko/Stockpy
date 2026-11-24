"""tests/test_edge_ratio_scoring_inputs.py

The realized Edge Ratio that reaches scoring (signals/edge_garch.py, the
MetaLabeler) on both the paper pipeline and the advisory/live-queue path:

* ``evaluation_engine.scoring_edge_ratios`` -- mean MFE / mean MAE over a
  symbol's past closed trades, NaN (absent) below the minimum, side-aware,
  windowed, lookahead-free (perturbation tests), unmeasurable trades skipped
  (truncated hold, one-session daily hold, scale mismatch) and shrunk toward
  1.0 by sample size (2026-11-23 paper-feedback fixes);
* ``pipeline.advisory_inputs.build_scoring_edge_ratio_map`` -- model trades
  only (``execution.model_trade_policy``), one closed-trades read per cycle
  through the sizing cache, ``{}`` on failure;
* ``engine.advisory._scoring_edge_ratio`` -- the advisory path's read of the
  map;
* end to end: with a seeded ledger both scoring paths score the same
  edge_garch contribution, and the "mathematical edge" half actually fires.
"""
from __future__ import annotations

import math
from typing import List, Optional, Tuple

import numpy as np
import pandas as pd
import pytest

from evaluation_engine import EvaluationEngine, scoring_edge_ratios

from tests._offline_network_guard import block_external_network  # noqa: F401  (fixture)

# Hermetic: this module reaches SEC EDGAR / Yahoo only by accident (see
# tests/_offline_network_guard.py); fail those calls like a blocked network does.
pytestmark = pytest.mark.usefixtures("block_external_network")


def _bars(n: int = 80, seed: int = 3, end: str = "2026-11-13") -> pd.DataFrame:
    rng = np.random.RandomState(seed)
    idx = pd.date_range(end=pd.Timestamp(end), periods=n, freq="B")
    close = 100.0 + np.cumsum(rng.normal(0.0, 1.0, n))
    return pd.DataFrame({
        "Open": close, "High": close + rng.uniform(0.2, 1.5, n),
        "Low": close - rng.uniform(0.2, 1.5, n), "Close": close,
        "Volume": 1e6,
    }, index=idx)


Row = Tuple[str, str, str, Optional[float], str]


def _trades(rows: List[Row], bars: Optional[pd.DataFrame] = None,
            strategy: Optional[str] = "main_pipeline") -> pd.DataFrame:
    """rows: (symbol, side, entry_ts, entry_price or None, exit_ts or "").

    A ``None`` entry price is the entry bar's Close (``bars`` required): a
    same-scale fill inside that session's range, as a real fill is."""
    out = []
    for s, side, e, px, x in rows:
        entry = pd.Timestamp(e)
        if px is None:
            if bars is not None and not EvaluationEngine._is_daily_index(bars.index):
                px = float(bars.loc[entry, "Close"])
            else:
                px = float(bars.loc[entry.normalize(), "Close"])
        out.append({
            "symbol": s, "side": side, "entry_ts": entry,
            "entry_price": px, "exit_ts": pd.Timestamp(x) if x else pd.NaT,
            "shares": 1.0, "strategy": strategy,
        })
    return pd.DataFrame(out)


def _ser(trades, bars, **kw):
    """scoring_edge_ratios with the raw-ratio knobs (min 3, no shrinkage) unless overridden."""
    kw.setdefault("min_trades", 3)
    kw.setdefault("lookback_trades", 20)
    kw.setdefault("prior_trades", 0)
    return scoring_edge_ratios(trades, bars if isinstance(bars, dict) else {"AAA": bars}, **kw)


def _oracle(bars: pd.DataFrame, trades: pd.DataFrame) -> float:
    """Independent expectation: the public per-trade calculate_edge_ratio,
    then mean MFE / mean MAE (no shrinkage)."""
    ee = EvaluationEngine()
    mfes, maes = [], []
    for rec in trades.to_dict("records"):
        res = ee.calculate_edge_ratio(bars, rec["entry_price"], rec["entry_ts"], rec["exit_ts"],
                                      side=rec["side"])
        mfes.append(res["MFE"])
        maes.append(res["MAE"])
    return float(np.mean(mfes) / np.mean(maes))


def _many(n: int, bars: pd.DataFrame, symbol: str = "AAA", start: int = 0,
          step: int = 6, hold: int = 4, side: str = "long") -> List[Row]:
    """``n`` non-overlapping multi-session holds entered at the entry bar's Close."""
    idx = bars.index
    rows = []
    for k in range(n):
        lo = start + k * step
        rows.append((symbol, side, str(idx[lo].date()), None, str(idx[lo + hold].date())))
    return rows


_THREE: List[Row] = [
    ("AAA", "long", "2026-09-01", None, "2026-09-10"),
    ("AAA", "long", "2026-09-21", None, "2026-10-02"),
    ("AAA", "long", "2026-10-12", None, "2026-10-20"),
]


def test_mean_mfe_over_mean_mae_matches_the_per_trade_metric():
    bars = _bars()
    trades = _trades(_THREE, bars)
    out = _ser(trades, bars)
    assert out["AAA"] == pytest.approx(_oracle(bars, trades), rel=1e-12)


def test_fewer_trades_than_the_minimum_is_absent_never_zero():
    bars = _bars()
    two = _trades(_THREE[:2], bars)
    assert "AAA" not in _ser(two, bars, min_trades=3)
    assert math.isfinite(_ser(two, bars, min_trades=2)["AAA"])


def test_short_trades_use_the_short_excursion():
    bars = _bars()
    trades = _trades([(s, "short", e, px, x) for s, _side, e, px, x in _THREE], bars)
    out = _ser(trades, bars)
    assert out["AAA"] == pytest.approx(_oracle(bars, trades), rel=1e-12)
    long_out = _ser(_trades(_THREE, bars), bars)
    assert out["AAA"] != pytest.approx(long_out["AAA"])


def test_zero_mae_is_unmeasurable():
    # A strict uptrend entered at each entry day's Low: a long never moves
    # against it -> mean MAE 0 -> NaN (absent), never a ratio of inf or 0.
    idx = pd.date_range(end="2026-11-13", periods=40, freq="B")
    close = np.linspace(100.0, 140.0, 40)
    bars = pd.DataFrame({"Open": close, "High": close + 0.5, "Low": close - 0.25,
                         "Close": close, "Volume": 1e6}, index=idx)
    rows = [("AAA", "long", str(idx[k].date()), float(bars["Low"].iloc[k]), str(idx[k + 3].date()))
            for k in (2, 10, 20)]
    assert _ser(_trades(rows), bars) == {}


def test_open_trades_and_unknown_sides_do_not_count():
    bars = _bars()
    rows = _THREE[:2] + [
        ("AAA", "long", "2026-10-26", 100.0, ""),                 # open
        ("AAA", "sideways", "2026-10-01", None, "2026-10-05"),  # unknown side
    ]
    assert "AAA" not in _ser(_trades(rows, bars), bars)


def test_lookback_keeps_the_most_recent_exits():
    bars = _bars()
    rows = [("AAA", "long", "2026-08-03", None, "2026-08-10"),
            ("AAA", "long", "2026-08-12", None, "2026-08-20")] + _THREE
    out = _ser(_trades(rows, bars), bars, lookback_trades=3)
    assert out["AAA"] == pytest.approx(_oracle(bars, _trades(_THREE, bars)), rel=1e-12)


def test_lookback_below_the_minimum_is_raised_to_it():
    bars = _bars()
    rows = _many(6, bars, start=2)
    out = _ser(_trades(rows, bars), bars, min_trades=5, lookback_trades=2)
    assert out["AAA"] == pytest.approx(_oracle(bars, _trades(rows[-5:], bars)), rel=1e-12)


def test_lookback_counts_measurable_trades_only():
    """A recent unmeasurable trade (here a one-session hold) does not use a
    lookback slot: the window reaches back to the next measurable trade."""
    bars = _bars()
    rows = [("AAA", "long", "2026-08-12", None, "2026-08-20")] + _THREE + [
        ("AAA", "long", "2026-11-02 14:30", None, "2026-11-02 19:00")]
    out = _ser(_trades(rows, bars), bars, lookback_trades=3)
    assert out["AAA"] == pytest.approx(_oracle(bars, _trades(_THREE, bars)), rel=1e-12)


def test_symbols_are_matched_case_insensitively_and_keyed_by_the_bars_key():
    bars = _bars()
    rows = [("aaa ", side, e, px, x) for _s, side, e, px, x in _THREE]
    out = _ser(_trades(rows, bars), {"AAA": bars, "BBB": bars})
    assert set(out) == {"AAA"}


@pytest.mark.parametrize("bad", [None, pd.DataFrame(), pd.DataFrame({"symbol": ["AAA"]})])
def test_bad_ledger_degrades_to_empty(bad):
    assert scoring_edge_ratios(bad, {"AAA": _bars()}, min_trades=1, lookback_trades=5) == {}


def test_bad_bars_for_one_symbol_leave_the_others():
    bars = _bars()
    rows = _THREE + [(("BBB",) + r[1:]) for r in _THREE]
    out = _ser(_trades(rows, bars), {"AAA": bars, "BBB": pd.DataFrame({"Close": [1.0]})})
    assert set(out) == {"AAA"}


# ---------------------------------------------------------------------------
# Unmeasurable trades (2026-11-23): truncated hold, one-session hold, scale
# ---------------------------------------------------------------------------

def test_truncated_hold_entry_before_the_first_bar_is_skipped():
    """The review's example: a $150 entry ~13 months ago against bars that
    start far above it. Measured from the first bar it would be a huge MFE,
    MAE 0 and a spurious +15; it is unmeasurable instead."""
    bars = _bars() * 1.85  # bars near $185
    bars["Volume"] = 1e6
    old = ("AAA", "long", "2025-10-15", 150.0, str(bars.index[5].date()))
    assert _ser(_trades([old]), bars, min_trades=1) == {}
    with_three = _ser(_trades([old] + _THREE, bars), bars)
    assert with_three["AAA"] == pytest.approx(_oracle(bars, _trades(_THREE, bars)), rel=1e-12)


def test_entry_on_the_first_bar_session_is_kept():
    bars = _bars()
    idx = bars.index
    rows = [("AAA", "long", str(idx[0].date()), None, str(idx[4].date()))] + _THREE
    trades = _trades(rows, bars)
    assert _ser(trades, bars, min_trades=4)["AAA"] == pytest.approx(_oracle(bars, trades), rel=1e-12)
    # One session earlier is truncated, so the minimum of 4 is no longer met.
    early = _trades([("AAA", "long", str((idx[0] - pd.offsets.BDay(1)).date()),
                      float(bars["Close"].iloc[0]), str(idx[4].date()))] + _THREE, bars)
    assert "AAA" not in _ser(early, bars, min_trades=4)


def _hourly(n: int = 120, seed: int = 5) -> pd.DataFrame:
    rng = np.random.RandomState(seed)
    idx = pd.date_range(end=pd.Timestamp("2026-11-13 20:00"), periods=n, freq="h")
    close = 100.0 + np.cumsum(rng.normal(0.0, 0.3, n))
    return pd.DataFrame({"Open": close, "High": close + rng.uniform(0.05, 0.4, n),
                         "Low": close - rng.uniform(0.05, 0.4, n), "Close": close,
                         "Volume": 1e5}, index=idx)


def test_intraday_truncated_hold_is_skipped_and_same_day_hold_is_kept():
    bars = _hourly()
    idx = bars.index
    before = ("AAA", "long", str(idx[0] - pd.Timedelta(hours=1)), float(bars["Close"].iloc[0]),
              str(idx[10]))
    same_day = ("AAA", "long", str(idx[20]), None, str(idx[25]))
    assert _ser(_trades([before], bars), bars, min_trades=1) == {}
    kept = _trades([same_day], bars)
    out = _ser(_trades([before, same_day], bars), bars, min_trades=1)
    assert out["AAA"] == pytest.approx(_oracle(bars, kept), rel=1e-12)


@pytest.mark.parametrize("entry,exit_", [
    ("2026-09-01 14:00", "2026-09-01 19:30"),   # 10:00 -> 15:30 ET, one session
    ("2026-09-01 22:00", "2026-09-02 00:30"),   # 18:00 -> 20:30 ET, still 09-01
])
def test_one_session_hold_on_daily_bars_is_skipped(entry, exit_):
    bars = _bars()
    assert _ser(_trades([("AAA", "long", entry, None, exit_)], bars), bars, min_trades=1) == {}


def test_two_session_hold_on_daily_bars_is_kept():
    bars = _bars()
    trades = _trades([("AAA", "long", "2026-09-01 14:00", None, "2026-09-02 15:00")], bars)
    out = _ser(trades, bars, min_trades=1)
    assert out["AAA"] == pytest.approx(_oracle(bars, trades), rel=1e-12)


def _one(px: float, side: str = "long") -> pd.DataFrame:
    return _trades([("AAA", side, "2026-09-01", px, "2026-09-10")])


@pytest.mark.parametrize("tol", [0.02, 0.0, 0.05])
def test_scale_check_boundary_is_inclusive_at_the_tolerance(tol):
    bars = _bars()
    day = bars.loc[pd.Timestamp("2026-09-01")]
    hi_edge = float(day["High"]) * (1.0 + tol)
    lo_edge = float(day["Low"]) * (1.0 - tol)
    # At the widened edge: kept (long above the High has MAE > 0; short below
    # the Low has MAE > 0, so both are measurable when kept).
    assert "AAA" in _ser(_one(hi_edge), bars, min_trades=1, scale_tolerance=tol)
    assert "AAA" in _ser(_one(lo_edge, "short"), bars, min_trades=1, scale_tolerance=tol)
    # Just past it: skipped.
    assert _ser(_one(np.nextafter(hi_edge, np.inf)), bars, min_trades=1, scale_tolerance=tol) == {}
    assert _ser(_one(np.nextafter(lo_edge, 0.0), "short"), bars, min_trades=1, scale_tolerance=tol) == {}


def test_scale_check_catches_a_split_and_uses_the_settings_default():
    from settings import Settings

    assert Settings.model_fields["EDGE_RATIO_SCALE_TOLERANCE"].default == pytest.approx(0.02)
    bars = _bars()
    close = float(bars.loc[pd.Timestamp("2026-09-01"), "Close"])
    # Raw pre-split fills against split-adjusted bars (2:1 and 1:2).
    assert _ser(_one(2.0 * close), bars, min_trades=1) == {}
    assert _ser(_one(0.5 * close, "short"), bars, min_trades=1) == {}
    assert "AAA" in _ser(_one(close), bars, min_trades=1)


def test_scale_check_skips_an_entry_session_without_a_bar():
    bars = _bars()
    # A date-only Saturday entry has no session bar to check against.
    assert _ser(_trades([("AAA", "long", "2026-09-05", 100.0, "2026-09-10")]), bars, min_trades=1) == {}


def test_scale_check_does_not_apply_to_intraday_bars():
    bars = _hourly()
    idx = bars.index
    # Entry outside the entry bar's range (no daily session to check): kept.
    px = float(bars["High"].iloc[20]) * 1.10
    out = _ser(_trades([("AAA", "long", str(idx[20]), px, str(idx[30]))]), bars, min_trades=1)
    assert "AAA" in out


# ---------------------------------------------------------------------------
# Minimum and shrinkage
# ---------------------------------------------------------------------------

def test_settings_defaults_min_10_lookback_20_prior_10():
    from settings import Settings

    f = Settings.model_fields
    assert f["EDGE_RATIO_SCORING_MIN_TRADES"].default == 10
    assert f["EDGE_RATIO_SCORING_LOOKBACK_TRADES"].default >= 20
    assert f["EDGE_RATIO_SCORING_PRIOR_TRADES"].default == 10


def test_function_defaults_mirror_the_settings_defaults():
    bars = _bars()
    rows = _many(10, bars)
    trades = _trades(rows, bars)
    assert scoring_edge_ratios(_trades(rows[:9], bars), {"AAA": bars}) == {}  # 9 < 10
    raw = _ser(trades, bars, min_trades=10)["AAA"]
    assert scoring_edge_ratios(trades, {"AAA": bars})["AAA"] == pytest.approx((10 * raw + 10) / 20, rel=1e-12)


def test_shrinkage_formula_and_k_zero_is_no_shrinkage():
    bars = _bars()
    trades = _trades(_THREE, bars)
    raw = _oracle(bars, trades)
    assert _ser(trades, bars, prior_trades=0)["AAA"] == pytest.approx(raw, rel=1e-12)
    for k in (1, 10, 50):
        got = _ser(trades, bars, prior_trades=k)["AAA"]
        assert got == pytest.approx((3 * raw + k * 1.0) / (3 + k), rel=1e-12)
        assert min(raw, 1.0) <= got <= max(raw, 1.0)
    # n is the number of MEASURABLE trades used: an unmeasurable trade adds nothing.
    plus_bad = _trades(_THREE + [("AAA", "long", "2026-11-02 14:30", None, "2026-11-02 19:00")], bars)
    assert _ser(plus_bad, bars, prior_trades=10)["AAA"] == pytest.approx((3 * raw + 10) / 13, rel=1e-12)


# ---------------------------------------------------------------------------
# Lookahead: mutate the future, the past is bit-identical
# ---------------------------------------------------------------------------

def test_perturbing_bars_after_the_last_exit_changes_nothing():
    bars = _bars()
    trades = _trades(_THREE, bars)
    base = _ser(trades, bars)
    mutated = bars.copy()
    after = mutated.index > pd.Timestamp("2026-10-20")
    mutated.loc[after, ["High", "Low", "Close"]] *= np.array([10.0, 0.1, 5.0])
    out = _ser(trades, mutated)
    assert out == base  # bit-identical


def test_perturbing_bars_after_the_as_of_changes_nothing_with_the_defaults():
    """Default knobs (min 10, shrinkage, scale check): every trade exits by
    the as-of; rewriting every bar after it (without cutting the history)
    leaves the value bit-identical, so no bar after a trade's exit -- and no
    later bar through the first-bar or scale checks -- is ever read."""
    bars = _bars(n=120)
    rows = _many(14, bars, start=1)
    trades = _trades(rows, bars)
    as_of = bars.index[90]
    assert (trades["exit_ts"] <= as_of).all()
    base = scoring_edge_ratios(trades, {"AAA": bars})
    assert math.isfinite(base["AAA"])
    mutated = bars.copy()
    later = mutated.index > as_of
    mutated.loc[later, ["High", "Low", "Close"]] *= np.array([3.0, 0.2, 2.0])
    assert scoring_edge_ratios(trades, {"AAA": mutated}) == base


def test_trades_exiting_after_the_last_bar_are_invisible():
    bars = _bars(end="2026-11-13")
    trades = _trades(_THREE, bars)
    base = _ser(trades, bars, lookback_trades=3)
    future = pd.concat([trades, _trades([
        ("AAA", "long", "2026-11-10", 50.0, "2026-11-16"),   # exits after the last bar
        ("AAA", "long", "2026-11-17", 50.0, "2026-11-20"),   # entirely in the future
    ])], ignore_index=True)
    out = _ser(future, bars, lookback_trades=3)
    assert out == base
    # ...and a future trade alone never makes a symbol measured.
    only_future = pd.concat([_trades(_THREE[:2], bars),
                             _trades([("AAA", "long", "2026-11-10", 100.0, "2026-11-16")])],
                            ignore_index=True)
    assert _ser(only_future, bars) == {}


def test_truncating_history_at_an_earlier_as_of_ignores_later_trades():
    bars = _bars()
    trades = _trades(_THREE, bars)
    early = bars[bars.index <= pd.Timestamp("2026-10-05")]
    out = _ser(trades, early, min_trades=2)
    assert out["AAA"] == pytest.approx(_oracle(early, _trades(_THREE[:2], bars)), rel=1e-12)


# ---------------------------------------------------------------------------
# The wrapper: model trades only, one closed-trades read per cycle
# ---------------------------------------------------------------------------

class _CountingStore:
    def __init__(self, df: pd.DataFrame):
        self.df = df
        self.reads = 0

    def closed_trades_df(self) -> pd.DataFrame:
        self.reads += 1
        return self.df.copy()


def _expected(closed: pd.DataFrame, bars_by_symbol) -> dict:
    """What the wrapper must return: model trades only, the settings' knobs."""
    from execution.model_trade_policy import filter_model_trades
    from settings import settings

    return scoring_edge_ratios(
        filter_model_trades(closed, strategy_col="strategy"), bars_by_symbol,
        min_trades=settings.EDGE_RATIO_SCORING_MIN_TRADES,
        lookback_trades=settings.EDGE_RATIO_SCORING_LOOKBACK_TRADES,
        prior_trades=settings.EDGE_RATIO_SCORING_PRIOR_TRADES,
        scale_tolerance=settings.EDGE_RATIO_SCALE_TOLERANCE,
    )


def test_wrapper_reads_the_ledger_once_per_sizing_cycle():
    from pipeline.advisory_inputs import build_scoring_edge_ratio_map
    from sizing.kelly import cached_closed_trades, sizing_cycle_cache

    store = _CountingStore(_trades(_many(12, _bars()), _bars()))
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
    assert build_scoring_edge_ratio_map({}, _CountingStore(_trades(_THREE, _bars()))) == {}


def test_wrapper_uses_the_settings_thresholds(monkeypatch):
    from pipeline.advisory_inputs import build_scoring_edge_ratio_map
    from settings import settings

    bars = _bars()
    store = _CountingStore(_trades(_THREE, bars))
    monkeypatch.setattr(settings, "EDGE_RATIO_SCORING_PRIOR_TRADES", 0, raising=False)
    monkeypatch.setattr(settings, "EDGE_RATIO_SCORING_MIN_TRADES", 4, raising=False)
    assert build_scoring_edge_ratio_map({"AAA": bars}, store) == {}
    monkeypatch.setattr(settings, "EDGE_RATIO_SCORING_MIN_TRADES", 3, raising=False)
    raw = build_scoring_edge_ratio_map({"AAA": bars}, store)["AAA"]
    assert raw == pytest.approx(_oracle(bars, _trades(_THREE, bars)), rel=1e-12)
    monkeypatch.setattr(settings, "EDGE_RATIO_SCORING_PRIOR_TRADES", 7, raising=False)
    assert build_scoring_edge_ratio_map({"AAA": bars}, store)["AAA"] == pytest.approx((3 * raw + 7) / 10)
    # The scale tolerance reaches the math: 0 skips a fill 1% above the High.
    above = _trades([("AAA", "long", "2026-09-01",
                      float(bars.loc[pd.Timestamp("2026-09-01"), "High"]) * 1.01, "2026-09-10")])
    store2 = _CountingStore(pd.concat([_trades(_THREE, bars), above], ignore_index=True))
    monkeypatch.setattr(settings, "EDGE_RATIO_SCORING_MIN_TRADES", 4, raising=False)
    monkeypatch.setattr(settings, "EDGE_RATIO_SCALE_TOLERANCE", 0.0, raising=False)
    assert build_scoring_edge_ratio_map({"AAA": bars}, store2) == {}
    monkeypatch.setattr(settings, "EDGE_RATIO_SCALE_TOLERANCE", 0.02, raising=False)
    assert "AAA" in build_scoring_edge_ratio_map({"AAA": bars}, store2)


def test_wrapper_keeps_allowlisted_model_trades_only(monkeypatch):
    """A manual MCP trade or a non-model strategy never reaches the score;
    widening settings.MODEL_TRADE_STRATEGIES lets it in."""
    from pipeline.advisory_inputs import build_scoring_edge_ratio_map
    from settings import settings

    bars = _bars()
    model = _trades(_many(10, bars), bars)
    manual = _trades(_many(11, bars, start=3, side="short"), bars, strategy="mcp_manual")
    untagged = _trades(_many(11, bars, start=2), bars, strategy=None)
    ledger = pd.concat([model, manual, untagged], ignore_index=True)

    out = build_scoring_edge_ratio_map({"AAA": bars}, _CountingStore(ledger))
    only_model = _expected(model, {"AAA": bars})
    assert out == only_model and math.isfinite(out["AAA"])
    # The non-model rows would have moved the value had they leaked in.
    leaked = scoring_edge_ratios(ledger, {"AAA": bars})
    assert leaked["AAA"] != pytest.approx(out["AAA"])
    # No model trades at all -> unmeasured.
    assert build_scoring_edge_ratio_map(
        {"AAA": bars}, _CountingStore(pd.concat([manual, untagged], ignore_index=True))) == {}

    monkeypatch.setattr(settings, "MODEL_TRADE_STRATEGIES", ["main_pipeline", "mcp_manual"], raising=False)
    widened = build_scoring_edge_ratio_map({"AAA": bars}, _CountingStore(ledger))
    assert widened == scoring_edge_ratios(pd.concat([model, manual], ignore_index=True), {"AAA": bars})


def test_wrapper_drops_operator_excluded_trades(monkeypatch):
    import execution.model_trade_policy as mtp
    from pipeline.advisory_inputs import build_scoring_edge_ratio_map

    bars = _bars()
    model = _trades(_many(10, bars), bars)
    store = _CountingStore(model)
    assert "AAA" in build_scoring_edge_ratio_map({"AAA": bars}, store)
    first_entry = pd.Timestamp(model["entry_ts"].iloc[0]).tz_localize("UTC").isoformat()
    monkeypatch.setitem(mtp.EXCLUDED_TRADES, (-1, "AAA", first_entry), "test: ruled out")
    assert build_scoring_edge_ratio_map({"AAA": bars}, store) == {}  # 9 < 10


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

def _seed(store, symbol: str, bars: pd.DataFrame, favourable: bool, n: int = 12, hold: int = 4) -> None:
    """``n`` closed long ``main_pipeline`` trades in the last 100 bars, each a
    ``hold``-session hold entered inside its entry day's range: just above
    the day's Low on the windows where price rose most from there
    (favourable: big MFE, tiny MAE), or just below the day's High on the
    windows where price fell most (the reverse). Enough measurable trades to
    clear the default minimum (10) and a ratio that stays past edge_garch's
    thresholds after the default shrinkage (k = 10)."""
    idx = bars.index
    lows = bars["Low"].to_numpy(dtype=float)
    highs = bars["High"].to_numpy(dtype=float)
    cands = []
    for lo in range(max(0, len(bars) - 100), len(bars) - hold - 1):
        hi = lo + hold
        rng = highs[lo] - lows[lo]
        px = lows[lo] + 0.1 * rng if favourable else highs[lo] - 0.1 * rng
        up = (highs[lo:hi + 1].max() - px) / px
        down = (px - lows[lo:hi + 1].min()) / px
        mfe, mae = max(0.0, up), max(0.0, down)
        cands.append(((mfe - 3 * mae) if favourable else (mae - 3 * mfe), lo, px))
    cands.sort(reverse=True)
    chosen: List[Tuple[int, float]] = []
    for _score, lo, px in cands:
        if all(abs(lo - c) > hold for c, _ in chosen):
            chosen.append((lo, px))
        if len(chosen) == n:
            break
    assert len(chosen) == n, (symbol, len(chosen))
    for lo, px in sorted(chosen):
        tid = store.record_trade(symbol, "long", idx[lo].to_pydatetime(), px, 1.0, strategy="main_pipeline")
        store.close_trade(tid, idx[lo + hold].to_pydatetime(), px)


def test_both_paths_score_the_same_realized_edge_and_it_fires():
    from scripts import scoring_parity_diff as spd
    from transactions_store import TransactionsStore

    inputs = spd.build_fixture_inputs("realistic")
    empty = spd.compute_paths(inputs, transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))

    store = TransactionsStore(db_url="sqlite:///:memory:")
    _seed(store, "UPT", inputs.bars["UPT"], favourable=True)
    _seed(store, "DNT", inputs.bars["DNT"], favourable=False)
    expected = _expected(store.closed_trades_df(), inputs.bars)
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
    expected = _expected(store.closed_trades_df(), inputs.bars)
    with spd.read_only_mode(store):
        spd.run_pipeline_path(inputs, transactions_store=store)
    assert captured["edge"]["UPT"] == pytest.approx(expected["UPT"], rel=1e-12)
    assert all(math.isnan(v) for s, v in captured["edge"].items() if s != "UPT")


def test_meta_labeler_feature_whitelist_still_carries_edge_ratio():
    """The MetaLabeler sees the scored value at inference through the live
    row; the whitelist entry must stay."""
    from ml.meta_bootstrap import LIVE_ROW_FEATURE_WHITELIST

    assert "edge_ratio" in LIVE_ROW_FEATURE_WHITELIST


# ---------------------------------------------------------------------------
# Per-trade / display paths: raw fill vs split-adjusted bars (2026-11-23)
# ---------------------------------------------------------------------------

def _split_adjusted_bars(split_day: str, ratio: float) -> pd.DataFrame:
    """A flat ~100 series whose bars BEFORE ``split_day`` are divided by
    ``ratio``, as a vendor serves them after a ratio:1 split."""
    idx = pd.date_range("2026-09-01", "2026-11-13", freq="B")
    close = pd.Series(100.0, index=idx)
    out = pd.DataFrame({"Open": close, "High": close + 1.0, "Low": close - 1.0,
                        "Close": close, "Volume": 1e6}, index=idx)
    pre = out.index < pd.Timestamp(split_day)
    for col in ("Open", "High", "Low", "Close"):
        out.loc[pre, col] = out.loc[pre, col] / ratio
    return out


def test_per_trade_path_leaves_a_split_trade_nan():
    """A 4:1 split during the hold: the raw $100 fill faces a ~$25 entry bar.
    calculate_edge_ratio must not report a ~75% MAE."""
    bars = _split_adjusted_bars("2026-10-15", 4.0)
    res = EvaluationEngine().calculate_edge_ratio(
        bars, 100.0, pd.Timestamp("2026-10-12"), pd.Timestamp("2026-10-20"), side="long")
    assert math.isnan(res["MAE"]) and math.isnan(res["MFE"]) and math.isnan(res["Edge Ratio"])


def test_per_trade_path_missing_entry_bar_is_unmeasurable():
    bars = _split_adjusted_bars("2026-01-01", 1.0).drop(index=[pd.Timestamp("2026-10-12")])
    assert EvaluationEngine._entry_unmeasurable_reason(
        100.0, bars.loc["2026-10-12":"2026-10-20"], pd.Timestamp("2026-10-12")
    ) == EvaluationEngine.SKIP_ENTRY_BAR_MISSING


def test_per_trade_path_same_scale_trade_is_measured():
    bars = _split_adjusted_bars("2026-01-01", 1.0)
    res = EvaluationEngine().calculate_edge_ratio(
        bars, 100.0, pd.Timestamp("2026-10-12"), pd.Timestamp("2026-10-20"), side="long")
    assert res["MAE"] == pytest.approx(0.01) and res["MFE"] == pytest.approx(0.01)
