"""Tests for scripts/lab_l3_label_check.py: L3's sector-label check."""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from execution.cost_model import TieredCostModel
from scripts import lab_backtest as lb
from scripts import lab_l3_label_check as lc
from validation import lab_books, lab_quality as lq

N = 80


def _world(*, label_drift=0.0, quality_drift=0.0, seed=3, periods=1100):
    """80 names; the even ones are labelled. ``label_drift`` lifts labelled names,
    ``quality_drift`` lifts names with high gross profitability (both per day)."""
    rng = np.random.default_rng(seed)
    days = pd.bdate_range("2009-01-02", periods=periods)
    names = [f"S{i:02d}" for i in range(N)]
    good = {n: (i // 2) % 2 == 0 for i, n in enumerate(names)}
    full = {n: f"sec{(i // 4) % 2}" for i, n in enumerate(names)}
    labels = {n: full[n] for i, n in enumerate(names) if i % 2 == 0}
    drift = {n: label_drift * (n in labels) + quality_drift * good[n] for n in names}
    closes = pd.DataFrame({n: 30 * np.exp(np.cumsum(rng.normal(drift[n], 0.01, periods))) for n in names}, index=days)
    filed = pd.date_range(days[0] - pd.Timedelta(days=200), days[-1], freq="QE")
    edgar = {n: pd.DataFrame({"accrual_ratio": rng.normal(0, 0.05, len(filed)),
                              "gross_profitability": rng.normal(0.6 if good[n] else 0.1, 0.02, len(filed))
                              if quality_drift else rng.normal(0.3, 0.1, len(filed))}, index=filed) for n in names}
    signals = lab_books.month_end_signal_days(days, months=lq.REBALANCE_MONTHS, start=days[100])
    universe = {s: tuple(names) for s in signals}
    data = {"adj_close": closes, "raw_close": closes.copy()}
    return data, {"calendar": days, "universe": universe, "members": names}, edgar, labels, full


def _frozen(world):
    data, u, edgar, labels, _ = world
    built = lq.build_l3_books(data["adj_close"], data["raw_close"], u["universe"], edgar, {}, labels, TieredCostModel(),
                              sleeve_cash=lb.SLEEVE_CASH, min_start=pd.Timestamp(lb.L3_STUDY_START))
    t0 = built["comparison_start"]
    return {"comparison_start": str(t0.date()),
            "primary_read": lb.compare(built["books"]["quality"].returns, built["books"]["multifactor"].returns, t0,
                                       n_draws=200)}


def _run(world, frozen=None):
    data, u, edgar, labels, full = world
    return lc.run_check(data, u, edgar, {}, labels, full, frozen or _frozen(world), TieredCostModel(), n_draws=200)


def _d(result, version):
    return result["versions"][version]["d_t"]["quality_minus_multifactor"]["d_t"]["mean_annualized"]


def test_a_pure_label_effect_disappears_once_both_arms_share_a_pool():
    r = _run(_world(label_drift=0.0015))
    assert r["status"] == "ok" and r["reproduction"]["matches"]
    assert _d(r, "as_frozen") > 0.10
    assert abs(_d(r, "rankable_only")) < 0.25 * _d(r, "as_frozen")
    assert abs(_d(r, "full_labels_rankable_only")) < 0.5 * _d(r, "as_frozen")
    assert r["pool_vs_everyone"]["labels"]["d_t"]["mean_annualized"] > 0.10
    assert r["labelled_members"] == {"labels": N // 2, "full": N}


def test_a_real_quality_effect_survives_every_version():
    r = _run(_world(quality_drift=0.0015))
    for version in lc.VARIANTS:
        assert _d(r, version) > 0.10, version


def test_no_number_is_reported_when_the_frozen_read_is_not_reproduced():
    world = _world(label_drift=0.0015)
    frozen = _frozen(world)
    frozen["primary_read"]["d_t"]["mean_annualized"] += 1e-4
    r = _run(world, frozen)
    assert r["status"] == "not_reproduced" and "versions" not in r


def test_the_shared_pool_is_what_both_arms_rank_and_never_sees_later_prices():
    data, u, edgar, labels, _ = _world()
    pool = lc.rankable_universe(data["adj_close"], data["raw_close"], u["universe"], edgar, {}, labels)
    assert all(set(v) == set(labels) for v in pool.values())
    s = sorted(pool)[3]
    later = data["adj_close"].copy()
    later.loc[later.index > s] = np.nan
    assert lc.rankable_universe(later, later, {s: u["universe"][s]}, edgar, {}, labels)[s] == pool[s]


def test_the_output_may_not_sit_beside_the_frozen_reads(tmp_path, capsys):
    frozen = tmp_path / "l3_quality_backtest.json"
    frozen.write_text(json.dumps({}))
    rc = lc.main(["--bars", "x", "--facts", "x", "--candidates", "x", "--frozen", str(frozen),
                  "--out", str(tmp_path / "out.json")])
    assert rc == 1 and not (tmp_path / "out.json").exists()
    assert "beside" in capsys.readouterr().err


def test_versions_are_the_registered_four():
    assert lc.VARIANTS == ("as_frozen", "rankable_only", "full_labels", "full_labels_rankable_only")
    assert lc.REPRODUCE_TOL == pytest.approx(1e-7)
