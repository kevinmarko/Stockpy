"""Tests for validation/lab_quality.py (paper lab study L3)."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from execution.cost_model import TieredCostModel
from validation import lab_quality as lq


#: Small test universes: measure input correlations on as few as 3 shared names.
SMALL = lq.L3Params(min_pair_values=3)


def _groups(sector_of):
    """Same rule as signals.sector_quality_rank.sector_peer_groups (sectors
    of 5 or more, plus a pool of thin sectors), without its heavy imports."""
    by = {}
    for t, s in sector_of.items():
        if s:
            by.setdefault(s, []).append(t)
    groups = {s: m for s, m in by.items() if len(m) >= 5}
    pool = [t for s, m in by.items() if len(m) < 5 for t in m]
    if len(pool) >= 5:
        groups["__pool__"] = pool
    return groups


# ---------------------------------------------------------------------------
# z-scores and composites
# ---------------------------------------------------------------------------

def test_zscore_guards_and_winsorizes():
    s = pd.Series([1.0, 2.0, 3.0, np.nan, 100.0], index=list("abcde"))
    z = lq.zscore(s, winsor=1.0)
    assert math.isnan(z["d"]) and z["e"] == 1.0 and z.dropna().abs().max() <= 1.0
    assert lq.zscore(pd.Series([5.0] * 6)).isna().all()  # no spread: no score
    assert lq.zscore(pd.Series([1.0, 2.0, 3.0]), min_values=5).isna().all()


def test_composite_is_sector_neutral():
    rng = np.random.default_rng(0)
    names = [f"N{i}" for i in range(20)]
    sector_of = {n: ("A" if i < 10 else "B") for i, n in enumerate(names)}
    inputs = pd.DataFrame(rng.normal(size=(20, 4)), index=names, columns=lq.QUALITY_INPUTS)
    base = lq.sector_neutral_composite(inputs, _groups(sector_of), SMALL)
    assert len(base) == 20  # every name scored, so the comparison below means something
    shifted = inputs.copy()
    shifted.loc[names[10:]] += 50.0  # sector B is "better" on every raw input
    after = lq.sector_neutral_composite(shifted, _groups(sector_of), SMALL)
    pd.testing.assert_series_equal(base.sort_index(), after.sort_index())


def test_composite_uses_the_inputs_a_group_has_and_never_fills():
    names = [f"B{i}" for i in range(6)] + ["LONE"]
    inputs = pd.DataFrame({
        "gross_profitability": [np.nan] * 7,  # banks: no gross profit line
        "accrual_ratio": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.9],
        "leverage": [-5, -4, -3, -2, -1, np.nan, -1.0],
        "earnings_vol": [np.nan] * 7,
    }, index=names)
    inputs.loc["B5", "accrual_ratio"] = np.nan  # B5 has nothing at all
    sector_of = {n: "Banks" for n in names[:6]}  # LONE has no sector
    score = lq.sector_neutral_composite(inputs, _groups(sector_of), SMALL)
    assert "LONE" not in score.index and "B5" not in score.index
    assert score.idxmax() == "B4" and score.idxmin() == "B0"


def test_input_with_too_few_values_in_a_group_is_skipped():
    names = [f"S{i}" for i in range(6)]
    inputs = pd.DataFrame({c: np.arange(6, dtype=float) for c in lq.QUALITY_INPUTS}, index=names)
    inputs["leverage"] = [100.0, np.nan, np.nan, np.nan, np.nan, -100.0]  # only 2 values
    score = lq.sector_neutral_composite(inputs, _groups({n: "X" for n in names}), SMALL)
    plain = lq.sector_neutral_composite(inputs.drop(columns="leverage"), _groups({n: "X" for n in names}), SMALL)
    assert len(score) == 6
    pd.testing.assert_series_equal(score, plain)


def test_multifactor_composite_falls_back_to_low_vol():
    inputs = pd.DataFrame({"low_vol": [-0.1, -0.2, -0.3, -0.4, -0.5, -0.6], "size": [np.nan] * 6},
                          index=list("abcdef"))
    score = lq.multifactor_composite(inputs)
    assert list(score.sort_values(ascending=False).index) == list("abcdef")


# ---------------------------------------------------------------------------
# Point-in-time inputs
# ---------------------------------------------------------------------------

def test_edgar_inputs_use_only_rows_filed_by_the_day():
    rows = pd.DataFrame({"accrual_ratio": [0.1, 0.9], "gross_profitability": [0.2, 0.8]},
                        index=pd.to_datetime(["2012-02-01", "2012-05-01"]))
    got = lq.edgar_inputs_asof({"A": rows}, ["A", "B"], pd.Timestamp("2012-04-30"))
    assert got.loc["A", "accrual_ratio"] == 0.1
    assert got.loc["B"].isna().all()  # no facts: missing, never a filler
    assert lq.edgar_inputs_asof({"A": rows}, ["A"], pd.Timestamp("2012-05-01")).loc["A", "accrual_ratio"] == 0.9


def _fund(rows):
    f = pd.DataFrame(rows, columns=list(lq.FUNDAMENTALS_COLUMNS))
    f["report_date"] = pd.to_datetime(f["report_date"])
    f["as_of_day"] = pd.to_datetime(f["as_of_day"])
    return f


def test_visible_reports_respect_report_and_write_dates():
    f = _fund([
        ("2012-01-31", "2012-01-31", 1.0, 0.5, 1e9),
        ("2012-04-30", "2012-04-30", 2.0, np.nan, 2e9),
        ("2012-04-30", "2012-05-03", 2.5, 0.7, 3e9),   # rewritten later; whole row wins
        ("2012-07-31", "2012-07-31", 3.0, 0.9, 4e9),
    ])
    v = lq.visible_reports(f, pd.Timestamp("2012-05-01"))
    assert list(v["eps"]) == [1.0, 2.0]
    assert math.isnan(v["debt_to_equity"].iloc[-1])  # never mixed with the later write
    v = lq.visible_reports(f, pd.Timestamp("2012-05-03"))
    assert list(v["eps"]) == [1.0, 2.5] and v["debt_to_equity"].iloc[-1] == 0.7


def test_earnings_yield_volatility_dedupes_needs_eight_and_ignores_splits():
    days = pd.bdate_range("2010-01-01", "2013-12-31")
    price = pd.Series(50.0, index=days)
    reports = pd.date_range("2010-03-31", periods=10, freq="QE")
    eps = [1.0, 1.1, 1.1, 0.9, 1.2, 1.0, 1.3, 1.1, 1.4, 1.2]  # one repeat
    f = _fund([(d, d, e, 0.5, 1e9) for d, e in zip(reports, eps)])
    v = lq.earnings_yield_volatility(f, price)
    distinct = [1.0, 1.1, 0.9, 1.2, 1.0, 1.3, 1.1, 1.4, 1.2][-8:]
    assert v == pytest.approx(np.std(np.diff(np.array(distinct) / 50.0), ddof=1))
    assert math.isnan(lq.earnings_yield_volatility(f.iloc[:7], price))

    # A 2-for-1 split after the 6th report: EPS and price both halve.
    split = reports[5] + pd.Timedelta(days=1)
    p2 = price.where(price.index < split, 25.0)
    eps2 = [e if d < split else e / 2 for d, e in zip(reports, eps)]
    f2 = _fund([(d, d, e, 0.5, 1e9) for d, e in zip(reports, eps2)])
    assert lq.earnings_yield_volatility(f2, p2) == pytest.approx(v)

    # An unpriceable report gives NaN, not a guess.
    assert math.isnan(lq.earnings_yield_volatility(f, price.loc[: "2011-01-01"]))


def test_fundamentals_inputs_signs_and_gaps():
    days = pd.bdate_range("2010-01-01", "2013-12-31")
    raw = pd.DataFrame({"A": 40.0, "B": 40.0}, index=days)
    reports = pd.date_range("2010-03-31", periods=9, freq="QE")
    fa = _fund([(d, d, 1.0 + 0.1 * (i % 3), 2.0, 5e9) for i, d in enumerate(reports)])
    got = lq.fundamentals_inputs_asof({"A": fa}, raw, ["A", "B"], pd.Timestamp("2012-06-30"))
    assert got.loc["A", "leverage"] == -2.0 and got.loc["A", "market_cap"] == 5e9
    assert got.loc["A", "earnings_vol"] < 0
    assert got.loc["B"].isna().all()


def test_low_vol_prefers_calm_names_and_needs_the_window():
    days = pd.bdate_range("2012-01-02", periods=80)
    rng = np.random.default_rng(1)
    closes = pd.DataFrame({
        "CALM": 50 * np.exp(np.cumsum(rng.normal(0, 0.005, 80))),
        "WILD": 50 * np.exp(np.cumsum(rng.normal(0, 0.03, 80))),
        "NEW": [np.nan] * 40 + list(50 * np.exp(np.cumsum(rng.normal(0, 0.005, 40)))),
    }, index=days)
    lv = lq.low_vol_asof(closes, ["CALM", "WILD", "NEW", "GONE"], days[-1], window=60)
    assert lv["CALM"] > lv["WILD"]
    assert math.isnan(lv["NEW"]) and math.isnan(lv["GONE"])


# ---------------------------------------------------------------------------
# Books
# ---------------------------------------------------------------------------

N = 40


def _world(seed=0, start="2009-01-02", periods=1300):
    rng = np.random.default_rng(seed)
    days = pd.bdate_range(start, periods=periods)
    names = [f"S{i:02d}" for i in range(N)]
    closes = pd.DataFrame({n: 30 * np.exp(np.cumsum(rng.normal(0.0003, 0.01 + 0.0005 * (i % 7), periods)))
                           for i, n in enumerate(names)}, index=days)
    sector_of = {n: f"sec{i % 4}" for i, n in enumerate(names)}
    q_ends = pd.date_range(days[0], days[-1], freq="QE")
    edgar, fund = {}, {}
    for i, n in enumerate(names):
        filed = q_ends + pd.Timedelta(days=40)
        edgar[n] = pd.DataFrame({"accrual_ratio": rng.normal(0, 0.05, len(filed)),
                                 "gross_profitability": rng.normal(0.3 + 0.01 * i, 0.05, len(filed))},
                                index=filed)
        fund[n] = _fund([(d + pd.Timedelta(days=40), d + pd.Timedelta(days=41),
                          rng.normal(2, 0.3), abs(rng.normal(1, 0.5)), 1e9 * (1 + i))
                         for d in q_ends])
    signals = [d for d in lq_signal_days(days)]
    universe = {s: tuple(names) for s in signals}
    return closes, closes.copy(), universe, edgar, fund, sector_of


def lq_signal_days(days):
    from validation.lab_books import month_end_signal_days

    return month_end_signal_days(days, months=lq.REBALANCE_MONTHS, start=days[100])


def _build(world, **kw):
    closes, raw, universe, edgar, fund, sector_of = world
    return lq.build_l3_books(closes, raw, universe, edgar, fund, sector_of, TieredCostModel(),
                             peer_groups_fn=_groups, **kw)


def test_books_rebalance_quarterly_with_the_band_and_log_coverage():
    out = _build(_world())
    q, m, c = out["books"]["quality"], out["books"]["multifactor"], out["books"]["control"]
    fills = sorted(q.holdings)
    assert all(f.month in (1, 4, 7, 10) for f in fills)
    assert set(q.holdings) == set(m.holdings) == set(c.holdings)
    # Band: 20% of 40 to enter, held while in the top 40%.
    assert all(8 <= len(h) <= 16 for h in q.holdings.values())
    assert all(8 <= len(h) <= 16 for h in m.holdings.values())
    assert q.holdings != m.holdings
    cov = out["coverage"]
    assert cov and all(r["members"] == N for r in cov)
    early = cov[0]
    assert early["earnings_vol"] == 0  # fewer than 8 reports yet: missing, not filled
    assert cov[-1]["earnings_vol"] == N
    table = lq.coverage_by_year(cov)
    assert table[0]["year"] == pd.Timestamp(cov[0]["signal_day"]).year
    assert 0.0 <= table[-1]["leverage"] <= 1.0


def test_comparison_start_respects_the_study_start():
    out = _build(_world(), min_start=pd.Timestamp("2010-06-01"))
    assert out["comparison_start"] >= pd.Timestamp("2010-06-01")
    assert out["comparison_start"].month in (7, 10)


def test_l3_decisions_never_see_data_from_the_fill_day_on():
    """Change every input from a fill day f onward (prices, EDGAR rows filed
    on or after f, fundamentals reported or written on or after f): the names
    picked at every fill up to f, and returns before f, must not move."""
    world = _world(seed=3)
    base = _build(world)
    fills = sorted(base["books"]["quality"].holdings)
    f = fills[len(fills) // 2]

    closes, raw, universe, edgar, fund, sector_of = world
    rng = np.random.default_rng(99)
    shock = pd.Series(np.where(closes.index >= f, 1.0, 0.0), index=closes.index)
    noise = pd.DataFrame(rng.normal(0, 0.2, closes.shape), index=closes.index, columns=closes.columns)
    c2 = closes * np.exp(noise.mul(shock, axis=0).cumsum())
    e2 = {}
    for n, r in edgar.items():
        r = r.copy()
        r.loc[r.index >= f] *= -5.0
        e2[n] = r
    fund2 = {}
    for n, r in fund.items():
        r = r.copy()
        late = (r["report_date"] >= f) | (r["as_of_day"] >= f)
        r.loc[late, ["eps", "debt_to_equity", "market_cap"]] *= -7.0
        fund2[n] = r
    after = _build((c2, c2.copy(), universe, e2, fund2, sector_of))
    for arm in ("quality", "multifactor", "control"):
        b, a = base["books"][arm], after["books"][arm]
        for d in fills:
            if d <= f:
                assert a.holdings[d] == b.holdings[d], (arm, d)
        pd.testing.assert_series_equal(a.returns.loc[: f - pd.Timedelta(days=1)],
                                       b.returns.loc[: f - pd.Timedelta(days=1)])


# ---------------------------------------------------------------------------
# Code review fixes
# ---------------------------------------------------------------------------

def test_count_balanced_mean_gives_every_input_count_the_same_spread():
    rng = np.random.default_rng(3)
    n = 400
    z = pd.DataFrame(rng.normal(size=(n, 4)), index=[f"N{i}" for i in range(n)])
    z.iloc[: n // 2, 1:] = np.nan  # half the names have one input, half have four
    plain = lq._mean_of_available(z)
    one, four = plain.iloc[: n // 2], plain.iloc[n // 2:]
    assert one.std() > 1.6 * four.std()  # the bias: one-input names fill the tails
    balanced = lq.count_balanced_mean(z)
    assert balanced.iloc[: n // 2].std() == pytest.approx(1.0, abs=0.12)
    assert balanced.iloc[n // 2:].std() == pytest.approx(1.0, abs=0.12)
    top = balanced.sort_values(ascending=False).index[: n // 5]
    share_one = np.mean([int(t[1:]) < n // 2 for t in top])
    assert 0.35 < share_one < 0.65  # roughly half, not most


def test_count_balanced_mean_uses_the_inputs_correlation():
    rng = np.random.default_rng(4)
    n = 300
    base = rng.normal(size=n)
    z = pd.DataFrame({"a": base, "b": base + rng.normal(scale=1e-3, size=n)}, index=[f"N{i}" for i in range(n)])
    out = lq.count_balanced_mean(z)
    # Two nearly identical inputs: their mean already has a spread of 1, so it is barely rescaled.
    pd.testing.assert_series_equal(out, lq._mean_of_available(z), rtol=1e-2, check_names=False)


def test_count_balanced_mean_does_not_blow_up_a_small_tight_group():
    rng = np.random.default_rng(5)
    n = 200
    z = pd.DataFrame(rng.normal(size=(n, 4)), index=[f"N{i}" for i in range(n)])
    z.iloc[:5, 3] = np.nan
    z.iloc[:5, :3] = [[0.40, 0.41, 0.42], [0.42, 0.40, 0.41], [0.41, 0.42, 0.40], [0.43, 0.39, 0.41],
                      [0.39, 0.43, 0.42]]
    out = lq.count_balanced_mean(z)
    # The scale comes from the measured correlations, not from these five
    # names' tiny spread, so their scores stay moderate.
    assert out.iloc[:5].abs().max() < 1.5


def test_count_balanced_mean_needs_a_measured_correlation():
    names = [f"N{i}" for i in range(40)]
    rng = np.random.default_rng(6)
    z = pd.DataFrame({"a": rng.normal(size=40), "b": np.nan}, index=names)
    z.iloc[:10, 1] = rng.normal(size=10)  # only 10 names hold both: too few to measure their correlation
    out = lq.count_balanced_mean(z)
    assert set(out.index) == set(names[10:])  # one-input names scored; two-input names need rho, so left out


def test_split_index_sees_splits_not_dividends():
    days = pd.bdate_range("2020-01-01", periods=6)
    adj = pd.DataFrame({"A": [100.0, 101.0, 102.0, 103.0, 104.0, 105.0]}, index=days)
    raw = pd.DataFrame({"A": [100.0, 101.0, 102.0 * 0.99, 103.0 * 0.99 / 4, 104.0 * 0.99 / 4, np.nan]},
                       index=days)
    idx = lq.split_index(raw, adj)["A"]
    assert list(idx.iloc[:3]) == [1.0, 1.0, 1.0]  # the 1% ex-dividend drop is not a split
    assert idx.iloc[3] == pytest.approx(0.25) and idx.iloc[5] == pytest.approx(0.25)


def test_earnings_yield_volatility_handles_rows_rewritten_after_a_split():
    days = pd.bdate_range("2010-01-01", "2013-12-31")
    reports = pd.date_range("2010-03-31", periods=9, freq="QE")
    eps = [1.0, 1.1, 0.9, 1.2, 1.0, 1.3, 1.1, 1.4, 1.2]
    split = pd.Timestamp("2012-06-15")
    raw = pd.Series(np.where(days < split, 80.0, 20.0), index=days)  # 4-for-1 split
    adj = pd.Series(20.0, index=days)
    splits = lq.split_index(raw.to_frame("A"), adj.to_frame("A"))["A"]
    honest = _fund([(d, d, e, 0.5, 1e9) for d, e in zip(reports, [e if d < split else e / 4
                                                                     for d, e in zip(reports, eps)])])
    want = lq.earnings_yield_volatility(honest, raw, splits=splits)
    # Every row backfilled in 2013, after the split, with EPS in post-split units.
    backfilled = _fund([(d, pd.Timestamp("2013-06-28"), e / 4, 0.5, 1e9) for d, e in zip(reports, eps)])
    got = lq.earnings_yield_volatility(backfilled, raw, splits=splits)
    assert got == pytest.approx(want)
    unadjusted = lq.earnings_yield_volatility(backfilled, raw)  # no split index: the bias the fix removes
    assert unadjusted != pytest.approx(want)


def test_inputs_older_than_the_age_limit_are_missing():
    day = pd.Timestamp("2014-03-31")
    old = pd.DataFrame({"accrual_ratio": [0.1], "gross_profitability": [0.2]},
                       index=pd.to_datetime(["2012-10-01"]))
    assert lq.edgar_inputs_asof({"A": old}, ["A"], day).loc["A", "accrual_ratio"] == 0.1  # no limit: old behaviour
    assert lq.edgar_inputs_asof({"A": old}, ["A"], day, max_age_days=400).loc["A"].isna().all()
    f = _fund([("2012-09-30", "2012-10-05", 1.0, 0.5, 1e9)])
    price = pd.DataFrame({"A": 50.0}, index=pd.bdate_range("2012-01-01", "2014-04-30"))
    got = lq.fundamentals_inputs_asof({"A": f}, price, ["A"], day)
    assert got.loc["A"].isna().all()
    fresh = lq.fundamentals_inputs_asof({"A": f}, price, ["A"], pd.Timestamp("2013-03-29"))
    assert fresh.loc["A", "leverage"] == -0.5 and fresh.loc["A", "market_cap"] == 1e9


def test_negative_debt_to_equity_is_missing_leverage_not_the_best_score():
    """Audit f0458: negative equity makes debt/equity negative, and -(de) turned
    the most distressed balance sheet into the highest 'low leverage' score."""
    days = pd.bdate_range("2010-01-01", "2013-12-31")
    raw = pd.DataFrame({"NEG": 40.0, "ZERO": 40.0, "POS": 40.0}, index=days)
    reports = pd.date_range("2010-03-31", periods=9, freq="QE")

    def book(de):
        return _fund([(d, d, 1.0 + 0.1 * (i % 3), de, 5e9) for i, d in enumerate(reports)])

    got = lq.fundamentals_inputs_asof({"NEG": book(-3.0), "ZERO": book(0.0), "POS": book(2.0)}, raw,
                                      ["NEG", "ZERO", "POS"], pd.Timestamp("2012-06-30"))
    assert math.isnan(got.loc["NEG", "leverage"])
    assert got.loc["NEG", "market_cap"] == 5e9          # the other inputs are untouched
    assert got.loc["ZERO", "leverage"] == 0.0           # no debt is a real, best leverage
    assert got.loc["POS", "leverage"] == -2.0
