"""Tests for validation/lab_ml_ranker.py (paper lab study L2, the ML ranker).

Every registered rule of docs/experiments/l2_ml_ranker.md (the registration and
its dated note of 2026-11-30) is pinned here: the features, the label and its
end t1, the blend, the model's fixed hyperparameters, the quarterly retrains
with the one-month purge, the IC gate, the fit diagnostics and the fail-closed
paths. The lookahead test mutates every price, fundamentals row and EDGAR row
after a date and checks every earlier ranking, prediction and target weight is
bit-identical. No network, no database, no files.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from validation import lab_books, lab_ml_ranker as m, lab_quality
from validation.purged_cv import CombinatorialPurgedCV


class FlatCost:
    """A cost model that charges a flat 5 bps (the books' arithmetic, not costs, is tested here)."""

    def calculate_cost(self, side, shares, price):
        return {"total_bps": 5.0}


COST = FlatCost()
#: The registered constants, with the data-size floors scaled to this small synthetic panel.
P = m.L2Params(panel_start="2009-01-01", walk_forward_start="2010-07-01", ic_gate_end="2012-12-31",
               min_train_months=6, min_train_rows=200, min_child_samples=20, n_estimators=20,
               ic_min_names=10, vol_min_returns=60, max_min_returns=10, cv_splits=4)


def make_companyfacts(seed: int, first_year: int = 2006, last_year: int = 2019, shares: float = 1e8,
                      equity_scale: float = 1.0, class_counts: int = 1) -> dict:
    """A synthetic EDGAR companyfacts payload: one 10-K per fiscal year (filed
    15 February of the next year) with net income, operating cash flow, gross
    profit, assets and stockholders' equity, and a dei share count dated the
    filing's cover page (``class_counts`` > 1 reports one count per class)."""
    rng = np.random.default_rng(seed)
    flows = {"NetIncomeLoss": [], "NetCashProvidedByUsedInOperatingActivities": [], "GrossProfit": []}
    assets, equity, dei = [], [], []
    for y in range(first_year, last_year + 1):
        filed = f"{y + 1}-02-15"
        base = dict(start=f"{y}-01-01", end=f"{y}-12-31", filed=filed, form="10-K", fy=y, fp="FY")
        a = float(rng.uniform(5e9, 5e10))
        flows["NetIncomeLoss"].append({**base, "val": float(rng.normal(0.05, 0.03) * a)})
        flows["NetCashProvidedByUsedInOperatingActivities"].append({**base, "val": float(rng.normal(0.07, 0.03) * a)})
        flows["GrossProfit"].append({**base, "val": float(rng.uniform(0.1, 0.5) * a)})
        inst = dict(end=f"{y}-12-31", filed=filed, form="10-K", fy=y, fp="FY")
        assets.append({**inst, "val": a})
        equity.append({**inst, "val": float(equity_scale * rng.uniform(0.2, 0.6) * a)})
        for k in range(class_counts):
            dei.append({"end": f"{y + 1}-02-01", "filed": filed, "form": "10-K", "fy": y, "fp": "FY",
                        "accn": f"0000-{y}", "val": float(shares * (1 + 0.5 * k))})
    usg = {c: {"units": {"USD": v}} for c, v in flows.items()}
    usg["Assets"] = {"units": {"USD": assets}}
    usg["StockholdersEquity"] = {"units": {"USD": equity}}
    total = float(sum(shares * (1 + 0.5 * k) for k in range(class_counts)))
    usg["WeightedAverageNumberOfSharesOutstandingBasic"] = {"units": {"shares": [
        {"start": f"{y}-01-01", "end": f"{y}-12-31", "filed": f"{y + 1}-02-15", "form": "10-K", "val": total}
        for y in range(first_year, last_year + 1)]}}
    return {"facts": {"us-gaap": usg, "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": dei}}}}}


def groups(sector_by_ticker):
    out = {}
    for k, v in sector_by_ticker.items():
        if v:
            out.setdefault(v, []).append(k)
    return out


def make(n=36, start="2008-01-01", end="2012-06-29", seed=7):
    rng = np.random.default_rng(seed)
    cal = pd.bdate_range(start, end)
    syms = [f"S{i:03d}" for i in range(n)]
    rets = rng.normal(0.0003, 0.015, size=(len(cal), n))
    closes = pd.DataFrame(100 * np.exp(np.cumsum(rets, axis=0)), index=cal, columns=syms)
    raw = closes * 1.0
    signals = lab_books.month_end_signal_days(cal, start=cal[260])
    universe = {s: tuple(syms) for s in signals}
    fund, edgar = {}, {}
    for i, s in enumerate(syms):
        rd = pd.date_range("2007-03-31", end, freq="QE")
        fund[s] = pd.DataFrame({"report_date": rd, "as_of_day": rd + pd.Timedelta(days=30),
                                "eps": rng.normal(2, 0.3, len(rd)), "debt_to_equity": rng.uniform(0.1, 2, len(rd)),
                                "market_cap": rng.uniform(1e9, 1e11, len(rd))})
        edgar[s] = make_companyfacts(1000 + i, shares=float(rng.uniform(5e7, 5e8)))
    sector_of = {s: ["Tech", "Energy", "Health"][i % 3] for i, s in enumerate(syms)}
    return {"closes": closes, "raw": raw, "universe": universe, "fund": fund, "edgar": edgar,
            "sectors": sector_of}


def build(d, **kw):
    kw.setdefault("params", P)
    return m.build_l2_books(d["closes"], d["raw"], d["universe"], d["fund"], d["edgar"], d["sectors"], COST,
                            peer_groups_fn=groups, **kw)


@pytest.fixture(scope="module")
def data():
    return make()


@pytest.fixture(scope="module")
def built(data):
    return build(data)


# ---------------------------------------------------------------------------
# The registered constants
# ---------------------------------------------------------------------------

def test_registered_constants_are_the_study_files():
    p = m.L2Params()
    assert p.top_frac == 0.2
    assert (p.mom12_skip, p.mom12_lookback, p.mom6_skip, p.mom6_lookback) == (22, 252, 22, 126)
    assert (p.vol_window, p.vol_min_returns, p.max_min_returns, p.bm_max_age_days) == (126, 100, 15, 400)
    assert (p.panel_start, p.walk_forward_start, p.ic_gate_end) == ("2010-01-01", "2017-01-01", "2026-12-31")
    assert p.retrain_months == (3, 6, 9, 12)
    assert (p.min_train_months, p.min_train_rows, p.ic_min_names, p.ic_t_bar) == (24, 1600, 30, 3.0)
    assert (p.cv_splits, p.cv_test_splits, p.cv_embargo_pct) == (6, 2, 0.01)
    lg = p.lgbm_params()
    # The arm table: a regressor, depth 3, at least 200 rows per leaf; the rest fixed in the dated note.
    assert lg["objective"] == "regression" and lg["max_depth"] == 3 and lg["min_child_samples"] == 200
    assert lg["num_leaves"] == 8 and lg["n_estimators"] == 200 and lg["learning_rate"] == 0.05
    assert lg["subsample"] == 1.0 and lg["colsample_bytree"] == 1.0
    assert lg["reg_alpha"] == 0.0 and lg["reg_lambda"] == 0.0
    assert lg["deterministic"] is True and lg["force_row_wise"] is True and lg["n_jobs"] == 1
    assert lg["random_state"] == 42
    assert m.FEATURES == ("mom_12_1", "mom_6_1", "rev_1m", "vol_6m", "max_1m", "book_to_market", "quality")
    assert m.SIGNS == {"mom_12_1": 1, "mom_6_1": 1, "rev_1m": -1, "vol_6m": -1, "max_1m": -1,
                       "book_to_market": 1, "quality": 1}


# ---------------------------------------------------------------------------
# Ranks, features, labels
# ---------------------------------------------------------------------------

def test_unit_rank_is_rank_minus_one_over_n_minus_one_with_missing_kept():
    r = m.unit_rank(pd.Series({"a": 3.0, "b": 1.0, "c": np.nan, "d": 2.0, "e": 2.0}))
    assert r["b"] == 0.0 and r["a"] == 1.0 and math.isnan(r["c"])
    assert r["d"] == r["e"] == pytest.approx(0.5)  # ties averaged: ranks 2.5 of 4 -> 1.5 / 3
    assert m.unit_rank(pd.Series({"a": 1.0, "b": np.nan})).isna().all()


def test_price_features_are_the_registered_definitions(data):
    c = data["closes"].copy()
    c.iloc[100:105, 3] = np.nan            # a gap for S003
    sigs = sorted(data["universe"])
    s = sigs[20]
    f = m.price_features(c, [s], P)[s]
    cal = c.index
    i = cal.get_loc(s)
    col = c["S001"]
    assert f.loc["S001", "mom_12_1"] == pytest.approx(col.iloc[i - 22] / col.iloc[i - 252] - 1, rel=1e-12)
    assert f.loc["S001", "mom_6_1"] == pytest.approx(col.iloc[i - 22] / col.iloc[i - 126] - 1, rel=1e-12)
    prev = s.replace(day=1) - pd.Timedelta(days=1)
    prev_end = cal[(cal.year == prev.year) & (cal.month == prev.month)].max()
    assert f.loc["S001", "rev_1m"] == pytest.approx(col.loc[s] / col.loc[prev_end] - 1, rel=1e-12)
    rets = col.pct_change()
    assert f.loc["S001", "vol_6m"] == pytest.approx(rets.iloc[i - 125:i + 1].std(ddof=1), rel=1e-10)
    month = rets[(cal.year == s.year) & (cal.month == s.month)]
    assert f.loc["S001", "max_1m"] == pytest.approx(month.max(), rel=1e-12)


def test_price_feature_minimum_counts_leave_a_name_missing_never_filled():
    cal = pd.bdate_range("2009-01-01", "2010-06-30")
    c = pd.DataFrame({"A": np.linspace(10, 20, len(cal)), "B": np.linspace(10, 20, len(cal))}, index=cal)
    s = lab_books.month_end_signal_days(cal)[-2]
    month = (cal.year == s.year) & (cal.month == s.month)
    c.loc[month & (cal < s - pd.Timedelta(days=4)), "B"] = np.nan  # leaves < 15 returns in the month
    f = m.price_features(c, [s], m.L2Params())[s]
    assert np.isfinite(f.loc["A", "max_1m"]) and math.isnan(f.loc["B", "max_1m"])
    short = m.price_features(c.iloc[:200], [lab_books.month_end_signal_days(cal[:200])[-1]], m.L2Params())
    assert next(iter(short.values()))["mom_12_1"].isna().all()  # fewer than 252 sessions


def test_label_is_fill_to_next_fill_return_carrying_a_delisted_name():
    cal = pd.bdate_range("2020-01-01", "2020-04-30")
    c = pd.DataFrame({"A": np.arange(len(cal), dtype=float) + 10, "B": np.arange(len(cal), dtype=float) + 50,
                      "C": np.arange(len(cal), dtype=float) + 30}, index=cal)
    sigs = lab_books.month_end_signal_days(cal)
    fills = lab_books.fill_days(cal, sigs)
    f0, f1 = fills[sigs[0]], fills[sigs[1]]
    c.loc[c.index > f0 + pd.Timedelta(days=5), "B"] = np.nan   # delisted after the fill
    c.loc[f0, "C"] = np.nan                                    # cannot be bought on the fill day
    labels, ends = m.label_returns(c, sigs, fills)
    lab = labels[sigs[0]]
    assert ends[sigs[0]] == f1
    assert lab["A"] == pytest.approx(c.loc[f1, "A"] / c.loc[f0, "A"] - 1, rel=1e-12)
    last_b = c["B"].loc[:f1].dropna().iloc[-1]
    assert lab["B"] == pytest.approx(last_b / c.loc[f0, "B"] - 1, rel=1e-12)
    assert math.isnan(lab["C"])
    assert sigs[-1] not in labels  # no later fill: no label


def _px(days, values):
    return pd.Series(values, index=pd.DatetimeIndex(days), dtype=float)


def test_book_to_market_is_edgar_equity_over_shares_times_the_as_traded_close():
    """Amendment item 1: B/M = equity filed by the day / (shares filed by the
    day x the split factor x the as-traded close on the day itself)."""
    facts = make_companyfacts(3, first_year=2015, last_year=2018, shares=2e8)
    days = pd.bdate_range("2017-01-02", "2019-12-31")
    raw = _px(days, 40.0)
    splits = _px(days, 1.0)
    eq = facts["facts"]["us-gaap"]["StockholdersEquity"]["units"]["USD"]
    day = pd.Timestamp("2018-06-29")
    out = m.book_to_market_asof(facts, raw, splits, day)
    want_eq = next(p["val"] for p in eq if p["end"] == "2017-12-31")   # filed 2018-02-15
    assert out["status"] == "ok" and out["bm"] == pytest.approx(want_eq / (2e8 * 40.0), rel=1e-12)
    # Visibility: on 2018-02-14 the 2017 filing is not public yet; the 2016 one is used.
    early = m.book_to_market_asof(facts, raw, splits, pd.Timestamp("2018-02-14"))
    assert early["equity"] == next(p["val"] for p in eq if p["end"] == "2016-12-31")
    # Stale: more than 400 days after the last filing (2019-02-15) -> missing, never carried.
    assert m.book_to_market_asof(facts, raw, splits, pd.Timestamp("2020-03-23"))["status"] in (
        "stale_equity", "no_price")
    stale = m.book_to_market_asof(facts, _px(pd.bdate_range("2017-01-02", "2020-06-30"), 40.0),
                                  _px(pd.bdate_range("2017-01-02", "2020-06-30"), 1.0), pd.Timestamp("2020-03-23"))
    assert stale["status"] == "stale_equity" and math.isnan(stale["bm"])
    # No close on the day itself: missing (no carried price).
    gap = raw.drop(day)
    assert m.book_to_market_asof(facts, gap, splits, day)["status"] == "no_price"
    # Negative book equity: a negative B/M, ranked, never dropped.
    neg = make_companyfacts(3, first_year=2015, last_year=2018, shares=2e8, equity_scale=-1.0)
    r = m.book_to_market_asof(neg, raw, splits, day)
    assert r["status"] == "ok" and r["bm"] < 0
    # Multi-class cover page and no facts: missing with their status.
    assert m.book_to_market_asof(make_companyfacts(3, 2015, 2018, class_counts=2), raw, splits, day)["status"] \
        == "multi_class"
    assert m.book_to_market_asof({}, raw, splits, day)["status"] == "no_facts"


def test_market_value_is_l8s_market_value_for_every_name_and_day(data):
    """One code path: wherever L8's E/P computes a market value, L2's equals it."""
    from validation import lab_value

    raw = data["raw"].copy()
    raw.iloc[600:, 2] = raw.iloc[600:, 2] / 3.0            # a 3-for-1 split in S002's as-traded closes
    splits = lab_quality.split_index(raw, data["closes"], 1.25)
    n = 0
    for sym in list(data["edgar"])[:6]:
        for day in sorted(data["universe"])[::5]:
            a = m.market_value_asof(data["edgar"][sym], raw[sym], splits[sym], day)
            b = lab_value.earnings_yield_asof(data["edgar"][sym], raw[sym], splits[sym], day)
            if b.get("market_value") is not None:
                assert a["status"] == "ok" and a["market_value"] == b["market_value"]
                n += 1
    assert n > 20


def test_a_later_split_or_dividend_does_not_change_past_book_to_market():
    """Known answer: a 2-for-1 split and a dividend after the signal day restate
    the adjusted history and halve the as-traded closes after the split, but
    leave every past B/M bit-identical."""
    facts = make_companyfacts(5, first_year=2015, last_year=2019, shares=1e8)
    days = pd.bdate_range("2015-01-02", "2020-06-30")
    raw = pd.DataFrame({"X": np.linspace(30.0, 60.0, len(days))}, index=days)
    adj = raw.copy()
    before = {}
    sigs = lab_books.month_end_signal_days(days)
    past = [d for d in sigs if pd.Timestamp("2016-02-29") <= d <= pd.Timestamp("2019-06-28")]  # after the first 10-K
    sp0 = lab_quality.split_index(raw, adj, 1.25)
    for d in past:
        before[d] = m.book_to_market_asof(facts, raw["X"], sp0["X"], d)["bm"]
    assert all(math.isfinite(v) for v in before.values())
    split_day, div_day = pd.Timestamp("2019-09-03"), pd.Timestamp("2019-11-01")
    raw2 = raw.copy()
    raw2.loc[raw2.index >= split_day, "X"] /= 2.0           # as traded: the price halves at the split
    adj2 = raw2.copy()
    adj2.loc[adj2.index < split_day, "X"] /= 2.0            # adjusted: history restated for the split
    adj2.loc[adj2.index < div_day, "X"] *= 0.99             # and for the dividend
    sp1 = lab_quality.split_index(raw2, adj2, 1.25)
    for d in past:
        after = m.book_to_market_asof(facts, raw2["X"], sp1["X"], d)["bm"]
        assert after == before[d], d                         # bit-identical
    later = m.book_to_market_asof(facts, raw2["X"], sp1["X"], pd.Timestamp("2019-12-31"))
    assert later["status"] == "ok"


def test_quality_feature_is_l3s_composite_ranked_within_the_month(data):
    rows = m.build_panel(data["closes"], data["raw"], data["universe"], data["fund"], data["edgar"],
                         data["sectors"], params=P, peer_groups_fn=groups)["rows"]
    s = sorted(data["universe"])[30]
    cal = data["closes"].index
    members = list(data["universe"][s])
    splits = lab_quality.split_index(data["raw"].reindex(cal), data["closes"], lab_quality.L3Params().split_threshold)
    traded = {c: data["raw"][c].dropna() for c in data["raw"].columns}
    from data.sneqr_quality_facts import sneqr_quality_frame

    frames = {k: sneqr_quality_frame(v) for k, v in data["edgar"].items()}
    q = m._quality_scores(members, s, frames, data["fund"], traded, splits, data["sectors"], groups)
    month = rows.xs(s, level=0)
    expect = m.unit_rank(q.reindex(month.index))
    assert np.allclose(month["quality"].to_numpy(), expect.to_numpy(), equal_nan=True)


def test_eligible_needs_all_five_price_features_and_blend_uses_the_signs():
    ranks = pd.DataFrame({"mom_12_1": [1.0, 0.0], "mom_6_1": [1.0, 0.0], "rev_1m": [0.0, 1.0],
                          "vol_6m": [0.0, 1.0], "max_1m": [0.0, 1.0], "book_to_market": [1.0, np.nan],
                          "quality": [np.nan, 0.0]}, index=["good", "bad"])
    b = m.blend_scores(ranks)
    assert b["good"] == pytest.approx(1.0) and b["bad"] == pytest.approx(0.0)


def test_panel_rows_are_only_eligible_names(data):
    c = data["closes"].copy()
    c.loc[c.index[-200]:, "S005"] = np.nan  # no momentum, volatility or max late on
    panel = m.build_panel(c, data["raw"], data["universe"], data["fund"], data["edgar"], data["sectors"],
                          params=P, peer_groups_fn=groups)
    last = panel["signals"][-1]
    assert "S005" not in panel["rows"].xs(last, level=0).index
    assert panel["rows"][list(m.PRICE_FEATURES)].notna().all().all()


# ---------------------------------------------------------------------------
# The walk-forward: retrains, the one-month purge, the books
# ---------------------------------------------------------------------------

def test_retrain_days_are_quarter_ends_plus_the_first_walk_forward_signal():
    sigs = [pd.Timestamp(d) for d in ("2016-11-30", "2016-12-30", "2017-01-31", "2017-02-28", "2017-03-31",
                                      "2017-04-28")]
    assert m.retrain_days(sigs) == [pd.Timestamp("2016-11-30"), pd.Timestamp("2016-12-30"),
                                    pd.Timestamp("2017-03-31")]


def test_every_fit_uses_only_labels_ended_by_its_retrain_day_the_one_month_purge(data, built):
    fits = built["fits"]
    assert fits and all(pd.Timestamp(f["retrain_day"]).month in P.retrain_months for f in fits[1:])
    sigs = sorted(data["universe"])
    for f in fits:
        r = pd.Timestamp(f["retrain_day"])
        assert pd.Timestamp(f["max_t1"]) <= r
        # The month before the rebalance has a label ending after it, so it is purged:
        # the newest training month is two signal days back.
        k = sigs.index(r)
        assert pd.Timestamp(f["last_month"]) == sigs[k - 2]


def test_a_retrain_day_t1_on_the_cutoff_is_in_and_one_day_later_is_out(data):
    panel = m.build_panel(data["closes"], data["raw"], data["universe"], data["fund"], data["edgar"],
                          data["sectors"], params=P, peer_groups_fn=groups)
    rows = panel["rows"]
    r = sorted(set(rows.index.get_level_values(0)))[24]
    seen = {}

    def fake_fit(X, y, params=P):
        seen.setdefault("months", sorted(set(X.index.get_level_values(0))))
        raise m.L2FitError("stop")

    t1 = pd.to_datetime(rows["t1"])
    cut = t1[t1.notna() & (t1 <= r)].max()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(m, "fit_model", fake_fit)
        with pytest.raises(m.L2FitError):
            m.walk_forward(rows, [cut], P)
    used = seen["months"]
    assert all(pd.Timestamp(rows.xs(u, level=0)["t1"].iloc[0]) <= cut for u in used)
    later = rows[pd.to_datetime(rows["t1"]) > cut].index.get_level_values(0)
    assert not set(used) & set(later)


def test_the_arms_hold_the_top_fifth_equal_weight_and_differ_only_in_the_combiner(data, built):
    sched = built["schedules"]
    assert set(sched) == {"gbm", "blend", "control"}
    assert list(sched["gbm"]) == list(sched["blend"])
    for f, w in sched["gbm"].items():
        n_el = next(h["eligible"] for h in built["held_log"] if h["fill_day"] == f.strftime("%Y-%m-%d"))
        assert len(w) == max(1, int(math.floor(0.2 * n_el + 1e-9)))
        assert all(v == pytest.approx(1.0 / len(w)) for v in w.values())
        assert len(sched["blend"][f]) == len(w)
    s0 = pd.Timestamp(built["walk_forward"]["first_signal"])
    preds = built["predictions"][s0]
    top = lab_books.top_selection(lab_books.rank_members(preds, preds.index), 0.2)
    first_fill = min(sched["gbm"])
    assert sorted(sched["gbm"][first_fill]) == sorted(top)
    assert min(sched["gbm"]) >= pd.Timestamp(P.walk_forward_start)
    # The random control is the shared monthly draw (lab/control/random's seed).
    s = pd.Timestamp(built["walk_forward"]["first_signal"])
    assert sorted(sched["control"][first_fill]) == lab_books.random_selection(data["universe"][s], s)


def test_comparison_starts_the_session_after_both_arms_first_fill(built):
    first = min(built["schedules"]["gbm"])
    cal = built["books"]["gbm"].returns.index
    assert built["comparison_start"] == cal[cal > first][0]


def test_two_builds_are_bit_identical(data, built):
    again = build(data, diagnostics=False)
    for arm in ("gbm", "blend"):
        assert again["schedules"][arm] == built["schedules"][arm]
    for s, v in built["predictions"].items():
        assert np.array_equal(v.to_numpy(), again["predictions"][s].to_numpy())


# ---------------------------------------------------------------------------
# Lookahead: mutate the future, the past is bit-identical
# ---------------------------------------------------------------------------

def _perturb_after(d, day, seed=11):
    rng = np.random.default_rng(seed)
    out = dict(d)
    for k in ("closes", "raw"):
        f = d[k].copy()
        later = f.index > day
        f.loc[later] = f.loc[later] * rng.uniform(0.3, 3.0, size=f.loc[later].shape)
        out[k] = f
    out["fund"] = {s: r.assign(eps=np.where(r["as_of_day"] > day, -r["eps"], r["eps"]))
                   for s, r in d["fund"].items()}
    out["edgar"] = {s: _perturb_facts(f, day) for s, f in d["edgar"].items()}
    return out


def _perturb_facts(facts, day):
    """Every EDGAR point filed after ``day`` changed (equity x7, shares x3,
    gross profit x9), plus a restatement of an old period filed after ``day``."""
    import copy

    f = copy.deepcopy(facts)
    cut = pd.Timestamp(day).strftime("%Y-%m-%d")
    for ns in f["facts"].values():
        for concept, body in ns.items():
            for unit, pts in body["units"].items():
                for p in pts:
                    if p["filed"] > cut:
                        p["val"] = p["val"] * {"StockholdersEquity": 7.0, "GrossProfit": 9.0}.get(concept, 3.0)
                if pts:
                    late = dict(pts[0])
                    late["filed"] = "2099-01-01"
                    late["val"] = late["val"] * 11.0
                    pts.append(late)
    return f


def test_lookahead_perturbation_past_rankings_predictions_and_weights_are_bit_identical(data, built):
    sigs = sorted(pd.Timestamp(s) for s in built["predictions"])
    cut = sigs[len(sigs) // 2]
    mutated = build(_perturb_after(data, cut), schedules_only=True)
    changed = False
    for s in sigs:
        a, b = built["predictions"][s], mutated["predictions"][s]
        if s <= cut:
            assert a.index.equals(b.index)
            assert np.array_equal(a.to_numpy(), b.to_numpy()), s       # bit-identical, not approx
            assert np.array_equal(built["blend_scores"][s].to_numpy(), mutated["blend_scores"][s].to_numpy())
        elif not (a.index.equals(b.index) and np.array_equal(a.to_numpy(), b.to_numpy())):
            changed = True
    assert changed, "the perturbation must change something after the cut, or the test proves nothing"
    fills = {pd.Timestamp(h["signal_day"]): pd.Timestamp(h["fill_day"]) for h in built["held_log"]}
    for s in sigs:
        if s <= cut:
            for arm in ("gbm", "blend"):
                assert built["schedules"][arm][fills[s]] == mutated["schedules"][arm][fills[s]]
    for a, b in zip(built["fits"], mutated["fits"]):
        if pd.Timestamp(a["retrain_day"]) <= cut:
            assert a == b


# ---------------------------------------------------------------------------
# The IC gate
# ---------------------------------------------------------------------------

def test_newey_west_t_matches_the_bartlett_formula_and_statsmodels():
    x = np.random.default_rng(1).normal(0.02, 0.1, 120)
    out = m.newey_west_t(x)
    assert out["lags"] == 4 == m.newey_west_lags(120)
    e = x - x.mean()
    var = e @ e / 120 + sum(2 * (1 - k / 5) * (e[k:] @ e[:-k]) / 120 for k in range(1, 5))
    assert out["t"] == pytest.approx(x.mean() / math.sqrt(var / 120), rel=1e-12)
    sm = pytest.importorskip("statsmodels.api")
    r = sm.OLS(x, np.ones_like(x)).fit(cov_type="HAC", cov_kwds={"maxlags": 4, "use_correction": False})
    assert out["t"] == pytest.approx(float(r.tvalues[0]), rel=1e-10)
    assert m.newey_west_t([0.1, 0.1, 0.1])["t"] is None    # degenerate: never a t
    assert m.newey_west_t([0.1, 0.2])["t"] is None


PIC = m.L2Params(ic_min_names=10, ic_gate_end="2030-12-31")


def _ic_rows(n_months=40, n_names=40, seed=3, strength=1.0, blend_strength=0.0):
    rng = np.random.default_rng(seed)
    cal = pd.bdate_range("2015-01-01", periods=n_months * 22 + 5)
    sigs = lab_books.month_end_signal_days(cal)[:n_months]
    fills = lab_books.fill_days(cal, sigs)
    frames, g, b = [], {}, {}
    for s in sigs:
        lab = pd.Series(rng.normal(0, 0.05, n_names), index=[f"N{i}" for i in range(n_names)])
        g[s] = strength * lab + rng.normal(0, 0.05, n_names)
        b[s] = blend_strength * lab + rng.normal(0, 0.05, n_names)
        fr = pd.DataFrame({"label_return": lab, "fill_day": fills[s]})
        fr.index = pd.MultiIndex.from_arrays([[s] * n_names, lab.index], names=["signal_day", "symbol"])
        frames.append(fr)
    return pd.concat(frames), g, b, sigs


def test_ic_gate_passes_only_when_t_is_above_3_and_gbm_beats_blend():
    rows, g, b, sigs = _ic_rows()
    out = m.ic_gate(rows, g, b, sigs, PIC)
    assert out["passes"] is True and out["gbm"]["t"] > 3 and out["months"] == len(sigs)
    assert out["gbm"]["mean"] > out["blend"]["mean"]
    # gbm's t above 3 but blend's mean IC higher: fails.
    rows2, g2, b2, _ = _ic_rows(blend_strength=3.0)
    fail = m.ic_gate(rows2, g2, b2, sigs, PIC)
    assert fail["passes"] is False and "not above blend's" in fail["reason"]
    # No signal: t below 3, fails.
    rows3, g3, b3, _ = _ic_rows(strength=0.0)
    assert m.ic_gate(rows3, g3, b3, sigs, PIC)["passes"] is False


def test_ic_gate_bar_is_strict_and_unmeasurable_fails_closed():
    rows, g, b, sigs = _ic_rows()
    t = m.ic_gate(rows, g, b, sigs, PIC)["gbm"]["t"]
    from dataclasses import replace

    assert m.ic_gate(rows, g, b, sigs, replace(PIC, ic_t_bar=t))["passes"] is False   # t equal to the bar
    assert m.ic_gate(rows, g, b, sigs, replace(PIC, ic_t_bar=t - 1e-9))["passes"] is True
    few = m.ic_gate(rows, g, b, sigs, replace(PIC, ic_min_names=41))                # every month too thin
    assert few["passes"] is False and few["months"] == 0 and few["unmeasured_months"] == len(sigs)
    assert m.ic_gate(rows, g, b, [], PIC)["passes"] is False


def test_ic_gate_reads_only_months_filled_by_the_registered_end_with_a_label():
    rows, g, b, sigs = _ic_rows()
    from dataclasses import replace

    end = rows["fill_day"].iloc[0] + pd.Timedelta(days=200)
    out = m.ic_gate(rows, g, b, sigs, replace(PIC, ic_gate_end=str(end.date())))
    assert 0 < out["months"] < len(sigs)
    assert all(pd.Timestamp(r["fill_day"]) <= end for r in out["monthly"])
    rows.loc[rows.index.get_level_values(0) == sigs[-1], "label_return"] = np.nan
    assert m.ic_gate(rows, g, b, sigs, PIC)["months"] == len(sigs) - 1


def test_the_read_carries_the_ic_gate_over_the_walk_forward_months(built):
    ic = built["ic_gate"]
    assert isinstance(ic["passes"], bool) and ic["t_bar"] == 3.0
    assert ic["months"] + ic["unmeasured_months"] == len(ic["monthly"])
    assert ic["first_month"] >= P.walk_forward_start


# ---------------------------------------------------------------------------
# Fit diagnostics: the model's own CPCV
# ---------------------------------------------------------------------------

def test_cv_diagnostics_report_n_trials_one_and_no_pbo(built):
    cv = built["cv"]
    assert cv["n_trials"] == 1 and cv["pbo"] is None and "not measurable" in cv["pbo_note"]
    assert cv["n_splits"] == math.comb(P.cv_splits, P.cv_test_splits)
    assert cv["train_rows_overlapping_test"] == 0
    assert cv["dsr"] is None or 0.0 <= cv["dsr"] <= 1.0


def test_cpcv_purging_zero_train_rows_whose_label_overlaps_a_test_block(data):
    panel = m.build_panel(data["closes"], data["raw"], data["universe"], data["fund"], data["edgar"],
                          data["sectors"], params=P, peer_groups_fn=groups)
    d = panel["rows"][panel["rows"]["label_rank"].notna()].sort_index(level=[0, 1])
    starts = d.index.get_level_values(0).to_numpy()
    t1 = pd.to_datetime(d["t1"]).to_numpy()
    cv = CombinatorialPurgedCV(n_splits=P.cv_splits, n_test_splits=P.cv_test_splits, embargo_pct=P.cv_embargo_pct)
    n = 0
    for tr, te, _ in cv.split(d[list(m.FEATURES)], d["label_rank"], pd.Series(t1, index=d.index)):
        for blk in m._blocks(np.asarray(te)):
            lo, hi = starts[blk].min(), t1[blk].max()
            assert int(((starts[tr] <= hi) & (t1[tr] >= lo)).sum()) == 0
            n += 1
    assert n >= P.cv_splits


def test_cv_diagnostics_fail_closed_when_the_splitter_does_not_purge(data, monkeypatch):
    panel = m.build_panel(data["closes"], data["raw"], data["universe"], data["fund"], data["edgar"],
                          data["sectors"], params=P, peer_groups_fn=groups)

    def leaky(self, X, y=None, t1=None):
        n = len(X)
        idx = np.arange(n)
        yield idx[: n // 2], idx[n // 2:], (0,)   # no purge at the boundary

    monkeypatch.setattr(CombinatorialPurgedCV, "split", leaky)
    with pytest.raises(m.L2FitError, match="overlap a test block"):
        m.cv_diagnostics(panel["rows"], P)


def test_probabilistic_sharpe_is_the_dsr_with_one_trial(monkeypatch):
    from scipy.stats import kurtosis, skew

    from settings import settings
    from validation.metrics import deflated_sharpe_ratio

    x = np.random.default_rng(5).normal(0.01, 0.04, 90)
    monkeypatch.setattr(settings, "VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED", True)
    sr = x.mean() / x.std(ddof=1)
    ref = deflated_sharpe_ratio(sr * math.sqrt(12), 1, 0.0, float(skew(x)), float(kurtosis(x, fisher=False)),
                                len(x), freq=12)
    assert m.probabilistic_sharpe(x) == pytest.approx(ref, rel=1e-12)
    assert m.probabilistic_sharpe([0.1, 0.1, 0.1]) is None


# ---------------------------------------------------------------------------
# Fail closed
# ---------------------------------------------------------------------------

def test_too_little_training_data_is_a_failed_fit(data):
    from dataclasses import replace

    with pytest.raises(m.L2FitError, match="too little training data"):
        build(data, params=replace(P, min_train_rows=10**6), schedules_only=True)
    with pytest.raises(m.L2FitError, match="too little training data"):
        build(data, params=replace(P, min_train_months=10**3), schedules_only=True)


def test_a_fit_that_raises_or_predicts_no_spread_fails_closed(data, monkeypatch):
    import lightgbm

    rows = m.build_panel(data["closes"], data["raw"], data["universe"], data["fund"], data["edgar"],
                         data["sectors"], params=P, peer_groups_fn=groups)["rows"]
    rows = rows[rows["label_rank"].notna()]
    X, y = rows[list(m.FEATURES)], rows["label_rank"]
    with pytest.raises(m.L2FitError, match="no spread"):
        m.fit_model(X, y * 0 + 0.5, P)           # constant labels: no split, no spread
    with pytest.raises(m.L2FitError, match="missing"):
        m.fit_model(X, y.where(y.index != y.index[0]), P)

    def boom(self, *a, **k):
        raise RuntimeError("lightgbm exploded")

    monkeypatch.setattr(lightgbm.LGBMRegressor, "fit", boom)
    with pytest.raises(m.L2FitError, match="exploded"):
        m.fit_model(X, y, P)


def test_a_universe_member_with_no_adjusted_bars_is_a_partial_fetch(data):
    d = dict(data)
    d["closes"] = data["closes"].drop(columns=["S007"])
    with pytest.raises(m.L2DataError, match="S007"):
        build(d, schedules_only=True)


def test_coverage_only_computes_no_label_return_or_fit(data, monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("the coverage pass must not compute this")

    monkeypatch.setattr(m, "label_returns", forbidden)
    monkeypatch.setattr(m, "fit_model", forbidden)
    monkeypatch.setattr(m, "simulate_book", forbidden)
    out = build(data, coverage_only=True)
    assert out["books"] == {} and out["coverage"]
    table = m.coverage_by_year(out["coverage"])
    assert table and all(0.0 <= r["quality"] <= 1.0 for r in table)
    assert sum(r["panel_rows"] for r in table) == out["panel_rows"]


def test_the_random_control_is_drawn_with_the_signal_day_seed(data, monkeypatch):
    """lab/control/random's rule: seeded by the sleeve id and the rebalance (signal) date only."""
    seen = []

    def spy(members, day, *a, **k):
        seen.append(pd.Timestamp(day))
        return lab_books.random_selection(members, day, *a, **k)

    monkeypatch.setattr(m, "random_selection", spy)
    out = build(data, schedules_only=True)
    signals = [pd.Timestamp(h["signal_day"]) for h in out["held_log"]]
    assert seen == signals


# ---------------------------------------------------------------------------
# Amendment of 2026-11-30: B/M lookahead, the coverage floor, the fit records,
# the missing-fundamentals diagnostic
# ---------------------------------------------------------------------------

def test_book_to_market_lookahead_perturbation_past_ranks_are_bit_identical(data):
    """Every EDGAR point filed after a signal day (and every price after it)
    is changed: every earlier month's book-to-market rank is bit-identical."""
    sigs = sorted(data["universe"])
    cut = sigs[len(sigs) // 2]
    a = m.build_panel(data["closes"], data["raw"], data["universe"], data["fund"], data["edgar"],
                      data["sectors"], params=P, peer_groups_fn=groups, with_labels=False)["rows"]
    pert = _perturb_after(data, cut)
    b = m.build_panel(pert["closes"], pert["raw"], data["universe"], pert["fund"], pert["edgar"],
                      data["sectors"], params=P, peer_groups_fn=groups, with_labels=False)["rows"]
    days = sorted(set(a.index.get_level_values(0)))
    past = [d for d in days if d <= cut]
    later = [d for d in days if d > cut]
    for d in past:
        x, y = a.xs(d, level=0)["book_to_market"], b.xs(d, level=0)["book_to_market"]
        assert x.index.equals(y.index) and np.array_equal(x.to_numpy(), y.to_numpy(), equal_nan=True), d
    assert any(not np.array_equal(a.xs(d, level=0)["book_to_market"].to_numpy(),
                                  b.xs(d, level=0)["book_to_market"].to_numpy(), equal_nan=True) for d in later)


def test_coverage_floor_is_80_percent_per_walk_forward_year_and_fails_the_read(data):
    from dataclasses import replace

    ok = build(data, coverage_only=True)["coverage_floor"]
    assert ok["passes"] is True and ok["bm_floor"] == 0.80 and ok["quality_floor"] == 0.80
    assert {y["year"] for y in ok["years"]} == {2010, 2011, 2012} and all(y["book_to_market"] >= 0.8 for y in ok["years"])
    d = dict(data)
    gone = list(data["edgar"])[:10]                    # 10 of 36 names: 72% B/M coverage
    d["edgar"] = {k: ({} if k in gone else v) for k, v in data["edgar"].items()}
    cov = build(d, coverage_only=True)["coverage_floor"]   # the coverage pass reports it and does not raise
    assert cov["passes"] is False and "book_to_market" in cov["reason"] and "below the 80% floor" in cov["reason"]
    with pytest.raises(m.L2DataError, match="coverage floor not met"):
        build(d, diagnostics=False)
    # The quality floor alone: drop the fundamentals rows too, so those names have no quality input.
    d["fund"] = {k: v for k, v in data["fund"].items() if k not in gone}
    both = build(d, coverage_only=True)["coverage_floor"]
    assert "quality on" in both["reason"]
    # The bar is ">=": a floor equal to the measured share passes.
    share = min(y["book_to_market"] for y in cov["years"])
    assert build(d, coverage_only=True, params=replace(P, bm_coverage_floor=share,
                                                       quality_coverage_floor=0.0))["coverage_floor"]["passes"]
    # Training years (before the walk-forward) are never gated.
    assert m.coverage_floor([{"fill_day": "2009-02-02", "members": 10, "book_to_market": 0, "quality": 0}], P)[
        "reason"] == "no walk-forward month in the coverage"


def test_the_floor_judges_2017_on_and_not_the_training_years_before_it():
    """The start is the registered 2017 again (2026-12-22, fourth note): 2017's shares are
    the coverage pass's own, 2016's are below the floor and only reported."""
    shares = {2016: (0.779, 0.782), 2017: (0.8013, 0.878), 2018: (0.8225, 0.9027)}

    def coverage(by_year):
        return [{"fill_day": f"{y}-{mo:02d}-03", "members": 10000, "book_to_market": bm * 10000,
                 "quality": q * 10000} for y, (bm, q) in by_year.items() for mo in range(1, 13)]

    got = m.coverage_floor(coverage(shares))
    assert got["passes"] is True and [y["year"] for y in got["years"]] == [2017, 2018]
    # The floor itself did not move: a judged year just below it still refuses the read.
    low = m.coverage_floor(coverage({**shares, 2017: (0.799, 0.878)}))
    assert low["passes"] is False and "2017: book_to_market" in low["reason"]
    # The book filled on the first session of January 2017 is the first judged month.
    edge = [{"fill_day": d, "members": 10, "book_to_market": 0, "quality": 0} for d in ("2016-12-01", "2017-01-03")]
    assert [(y["year"], y["months"]) for y in m.coverage_floor(edge)["years"]] == [(2017, 1)]


def test_every_fit_carries_its_model_hash_string_version_and_seed(built):
    import hashlib

    import lightgbm

    fits, strings = built["fits"], built["model_strings"]
    assert [f["retrain_day"] for f in fits] == sorted(strings)
    for f in fits:
        assert f["model_sha256"] == hashlib.sha256(strings[f["retrain_day"]].encode()).hexdigest()
        assert f["lightgbm_version"] == lightgbm.__version__ and f["seed"] == 42
        assert "_model_string" not in f


def test_the_read_reports_each_arms_share_of_book_missing_fundamentals(data):
    d = dict(data)
    gone = list(data["edgar"])[:3]
    d["edgar"] = {k: ({} if k in gone else v) for k, v in data["edgar"].items()}
    out = build(d, diagnostics=False)
    for h in out["held_log"]:
        for arm in ("gbm", "blend"):
            held = list(out["schedules"][arm][pd.Timestamp(h["fill_day"])])
            want = sum(1 for n in held if n in gone) / len(held)
            assert h[f"{arm}_missing_bm"] == pytest.approx(want)
            assert 0.0 <= h[f"{arm}_missing_quality"] <= 1.0
    s = m.missing_fundamentals_summary(out["held_log"])
    assert set(s) == {"gbm_missing_bm_mean", "gbm_missing_quality_mean", "blend_missing_bm_mean",
                      "blend_missing_quality_mean"}


def test_panel_book_to_market_uses_the_as_traded_close(data):
    """The panel's B/M ranks come from the as-traded closes (each name priced at
    its own scale here), not the dividend-adjusted ones."""
    rng = np.random.default_rng(9)
    raw = data["raw"] * rng.uniform(0.5, 4.0, size=data["raw"].shape[1])   # per-name scale, no splits
    rows = m.build_panel(data["closes"], raw, data["universe"], data["fund"], data["edgar"], data["sectors"],
                         params=P, peer_groups_fn=groups, with_labels=False)["rows"]
    s = sorted(set(rows.index.get_level_values(0)))[20]
    month = rows.xs(s, level=0)
    splits = lab_quality.split_index(raw, data["closes"], 1.25)
    bm = m.book_to_market_frame(data["edgar"], raw, splits, list(month.index), s)["bm"]
    assert np.allclose(month["book_to_market"].to_numpy(), m.unit_rank(bm).reindex(month.index).to_numpy(),
                       equal_nan=True, rtol=0, atol=0)


def test_market_value_stays_on_l8s_path_in_the_2026_12_20_edge_cases():
    """L2's market value is L8's code path as registered (batch review 30 br016,
    br019 and the cover-date split, 2026-12-20): an amendment with an older
    cover date, a split between a cover date and its filing, and a value repeated
    inside one filing all give L2 exactly L8's answer."""
    from validation import lab_value

    def pt(end, val, filed, accn):
        return {"end": end, "val": val, "filed": filed, "form": "10-K", "accn": accn}

    def facts(dei):
        ni = {"start": "2019-01-01", "end": "2019-12-31", "val": 1e6, "filed": "2020-02-14", "form": "10-K",
              "fy": 2019, "fp": "FY", "accn": "ni"}
        # Each share filing also reports an average equal to its count, so the
        # share check of 2026-12-22 passes and the values are compared.
        av = [{"start": "2019-01-01", "end": p["end"], "val": p["val"], "filed": p["filed"], "form": "10-K",
               "accn": p["accn"]} for p in dei]
        return {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": [ni]}},
                                      "WeightedAverageNumberOfSharesOutstandingBasic": {"units": {"shares": av}}},
                          "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": list(dei)}}}}}

    cal = pd.bdate_range("2019-06-03", "2021-12-31")
    day = pd.Timestamp("2020-06-30")
    cases = {
        "amendment": (facts([pt("2020-02-01", 1.1e6, "2020-02-14", "k"),
                             pt("2019-02-01", 1.0e6, "2020-03-10", "amend")]), None),
        "split_cover_to_filing": (facts([pt("2020-02-01", 1e6, "2020-02-14", "k")]), "2020-02-07"),
        "repeat_in_one_filing": (facts([pt("2020-02-01", 1e6, "2020-02-14", "k"),
                                        pt("2020-02-01", 1e6, "2020-02-14", "k")]), None),
    }
    for name, (f, split_on) in cases.items():
        adj = pd.Series(50.0, index=cal)
        raw = adj.copy()
        if split_on:
            raw.loc[pd.Timestamp(split_on):] *= 0.5
        splits = lab_quality.split_index(raw.to_frame("X"), adj.to_frame("X"))["X"]
        a = m.market_value_asof(f, raw, splits, day)
        b = lab_value.earnings_yield_asof(f, raw, splits, day)
        assert a["status"] == b["status"], name
        assert a.get("market_value") == b.get("market_value"), name
        if name == "split_cover_to_filing":
            assert a["status"] == "ok", name      # not two failures agreeing
    # The repeat is multi-class on both sides; the split case is scaled on both.
    assert m.market_value_asof(*([cases["repeat_in_one_filing"][0]] + [None, None, day]))["status"] == "multi_class"


def test_book_to_market_reads_the_share_count_once_and_passes_it_on(monkeypatch):
    """Batch review 31: book_to_market_asof hands its reading to market_value_asof."""
    from validation import lab_value

    facts = make_companyfacts(3, first_year=2015, last_year=2018, shares=2e8)
    days = pd.bdate_range("2017-01-02", "2019-12-31")
    raw, splits = _px(days, 40.0), _px(days, 1.0)
    day = pd.Timestamp("2018-06-29")
    real = lab_value.share_count_one_filing
    calls = []
    monkeypatch.setattr(lab_value, "share_count_one_filing", lambda *a, **k: calls.append(a) or real(*a, **k))
    out = m.book_to_market_asof(facts, raw, splits, day)
    assert out["status"] == "ok"
    assert len(calls) == 1


def test_market_value_with_shares_passed_equals_without():
    from validation import lab_value

    facts = make_companyfacts(3, first_year=2015, last_year=2018, shares=2e8)
    days = pd.bdate_range("2017-01-02", "2019-12-31")
    raw, splits = _px(days, 40.0), _px(days, 1.0)
    day = pd.Timestamp("2018-06-29")
    plain = m.market_value_asof(facts, raw, splits, day)
    given = m.market_value_asof(facts, raw, splits, day, shares=lab_value.share_count_one_filing(facts, day.date()))
    assert plain["status"] == "ok" and given == plain


# --- the data fixes of 2026-12-22 (L2's dated note) ----------------------------

TOTAL_EQ = "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"


def _instant(end, val, filed):
    return {"end": end, "val": val, "filed": filed, "form": "10-K", "accn": f"eq-{filed}"}


def _equity_facts(parent=(), total=(), minority=(), ifrs=()):
    facts = {"facts": {}}
    for ns, concept, pts in (("us-gaap", "StockholdersEquity", parent), ("us-gaap", TOTAL_EQ, total),
                             ("us-gaap", "MinorityInterest", minority),
                             ("ifrs-full", "EquityAttributableToOwnersOfParent", ifrs)):
        if pts:
            facts["facts"].setdefault(ns, {})[concept] = {"units": {"USD": list(pts)}}
    return facts


def _equity(facts, day="2020-06-30"):
    value, ns = m.book_equity_asof(facts, pd.Timestamp(day))
    return (None, None) if value is None else (value.value, ns)


def test_book_equity_uses_the_total_less_the_minority_share_when_the_parent_label_is_missing():
    end, filed = "2019-12-31", "2020-02-14"
    both = _equity_facts(total=[_instant(end, 100.0, filed)], minority=[_instant(end, 15.0, filed)])
    assert _equity(both) == (85.0, "us-gaap")
    # No minority share reported: the total is used as filed.
    assert _equity(_equity_facts(total=[_instant(end, 100.0, filed)])) == (100.0, "us-gaap")
    # A minority share of another period is never subtracted.
    other = _equity_facts(total=[_instant(end, 100.0, filed)],
                          minority=[_instant("2018-12-31", 15.0, "2019-02-14")])
    assert _equity(other) == (100.0, "us-gaap")
    # Both labels for the same period: the parent's own figure wins.
    tie = _equity_facts(parent=[_instant(end, 80.0, filed)], total=[_instant(end, 100.0, filed)],
                        minority=[_instant(end, 15.0, filed)])
    assert _equity(tie) == (80.0, "us-gaap")
    # The parent label stopped a year ago: the later total is used.
    stopped = _equity_facts(parent=[_instant("2018-12-31", 80.0, "2019-02-14")],
                            total=[_instant(end, 100.0, filed)], minority=[_instant(end, 15.0, filed)])
    assert _equity(stopped) == (85.0, "us-gaap")
    ifrs = _equity_facts(ifrs=[_instant(end, 70.0, filed)])
    assert _equity(ifrs) == (70.0, "ifrs-full")
    assert _equity(_equity_facts()) == (None, None)


def test_book_equity_never_reads_a_fact_filed_after_the_day():
    base = _equity_facts(total=[_instant("2019-12-31", 100.0, "2020-02-14")])
    later = _equity_facts(total=[_instant("2019-12-31", 100.0, "2020-02-14")],
                          parent=[_instant("2020-03-31", 1.0, "2020-07-01")],
                          minority=[_instant("2019-12-31", 40.0, "2020-07-01")])
    assert _equity(base) == _equity(later) == (100.0, "us-gaap")
    assert _equity(later, day="2020-08-31") == (1.0, "us-gaap")     # the perturbation is not a no-op


def test_a_count_that_disagrees_with_its_filings_average_gives_no_book_to_market():
    facts = make_companyfacts(3, first_year=2015, last_year=2018, shares=2e8)
    for p in facts["facts"]["us-gaap"]["WeightedAverageNumberOfSharesOutstandingBasic"]["units"]["shares"]:
        p["val"] = 4e8                                   # the count is half: one of two classes
    days = pd.bdate_range("2017-01-02", "2019-12-31")
    out = m.book_to_market_asof(facts, _px(days, 40.0), _px(days, 1.0), pd.Timestamp("2018-06-29"))
    assert out["status"] == "share_mismatch" and math.isnan(out["bm"]) and out["market_value"] is None
    del facts["facts"]["us-gaap"]["WeightedAverageNumberOfSharesOutstandingBasic"]
    out = m.book_to_market_asof(facts, _px(days, 40.0), _px(days, 1.0), pd.Timestamp("2018-06-29"))
    assert out["status"] == "no_share_check" and out["market_value"] is None
