"""validation/lab_recipe.py: the quarterly ranking recipe of paper-lab wave 5, on synthetic data only."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from validation import lab_recipe as lr
from validation.lab_books import month_end_signal_days



@pytest.fixture()
def cost():
    from execution.cost_model import TieredCostModel

    return TieredCostModel()


def _recipe(**kw):
    base = dict(treatment="trt", statuses=("bad", "ok"), floor_year=2010, min_years=1, by_sector=False,
                min_ranked_median=1)
    return lr.Recipe(**{**base, **kw})


def _world(years=(2010, 2012), n=20, seed=0):
    cal = pd.bdate_range(f"{years[0]}-01-01", f"{years[1]}-12-31")
    names = [f"N{i:02d}" for i in range(n)]
    rng = np.random.default_rng(seed)
    closes = pd.DataFrame(50 * np.exp(np.cumsum(rng.normal(0, 0.01, (len(cal), n)), axis=0)), index=cal, columns=names)
    universe = {d: tuple(names) for d in month_end_signal_days(cal)}
    return cal, names, closes, universe


def _scorer(value, bad=()):
    """``value(symbol, day)`` as the score; names in ``bad`` are not measured."""
    def score(members, day, groups):
        ok = [m not in bad for m in members]
        return pd.DataFrame({"score": [float(value(m, day)) if k else np.nan for m, k in zip(members, ok)],
                             "status": ["ok" if k else "bad" for k in ok]}, index=list(members))
    return score


def test_only_quarter_end_signals_fill_the_next_session_and_the_top_fifth_is_held():
    cal, names, _c, uni = _world()
    out = lr.recipe_schedules(_recipe(), cal, uni, _scorer(lambda m, d: int(m[1:])))
    assert {pd.Timestamp(r["signal_day"]).month for r in out["log"]} == {3, 6, 9, 12}
    trt, pool = out["schedules"]["trt"], out["schedules"][lr.POOL]
    assert sorted(trt) == sorted(pool)
    for r, fill in zip(out["log"], sorted(trt)):
        assert fill == cal[cal.get_loc(pd.Timestamp(r["signal_day"])) + 1]
    assert all(sorted(w) == ["N16", "N17", "N18", "N19"] for w in trt.values())
    assert all(sorted(w) == names and sum(w.values()) == pytest.approx(1.0) for w in pool.values())


def test_a_held_name_stays_in_the_top_forty_percent_and_is_sold_below_it():
    cal, _n, _c, uni = _world()
    days = [d for d in sorted(uni) if d.month in (3, 6, 9, 12)]
    # N19 ranks 1st, then 8th of 20 (inside 40%), then 9th (outside).
    place = {days[0]: 99.0, days[1]: 11.5, days[2]: 10.5}
    out = lr.recipe_schedules(_recipe(), cal, uni,
                              _scorer(lambda m, d: place.get(d, 0.0) if m == "N19" else int(m[1:])))
    fills = sorted(out["schedules"]["trt"])
    held = [sorted(out["schedules"]["trt"][f]) for f in fills[:3]]
    assert held[0] == ["N16", "N17", "N18", "N19"]
    assert held[1] == ["N15", "N16", "N17", "N18", "N19"]
    assert "N19" not in held[2]


def test_ties_break_by_symbol():
    cal, _n, _c, uni = _world()
    out = lr.recipe_schedules(_recipe(), cal, uni, _scorer(lambda m, d: 1.0))
    assert sorted(next(iter(out["schedules"]["trt"].values()))) == ["N00", "N01", "N02", "N03"]


def test_unmeasured_names_are_in_neither_arm_but_stay_in_the_coverage_denominator():
    cal, names, _c, uni = _world()
    out = lr.recipe_schedules(_recipe(), cal, uni, _scorer(lambda m, d: int(m[1:]), bad={"N19", "N18"}))
    assert all(not {"N18", "N19"} & (set(out["schedules"]["trt"][f]) | set(out["schedules"][lr.POOL][f]))
               for f in out["schedules"]["trt"])
    row = out["log"][0]
    assert (row["eligible"], row["ranked"], row["status_bad"], row["status_ok"]) == (20, 18, 2, 18)


def test_sector_ranking_excludes_the_listed_sectors_and_never_ranks_a_name_without_a_label():
    cal, names, _c, uni = _world(n=40)
    sector = {m: ("Energy" if i < 15 else "Technology" if i < 30 else "Real Estate" if i < 35 else None)
              for i, m in enumerate(names)}
    out = lr.recipe_schedules(_recipe(by_sector=True, exclude_sectors=("Real Estate",)), cal, uni,
                              _scorer(lambda m, d: int(m[1:])), sector)
    row = out["log"][0]
    assert (row["members"], row["eligible"], row["ranked"], row["groups"]) == (40, 35, 30, 2)
    held = sorted(next(iter(out["schedules"]["trt"].values())))
    assert held == ["N12", "N13", "N14", "N27", "N28", "N29"]  # three of fifteen from each sector


def test_side_scores_get_their_own_books_on_the_same_pool():
    cal, _n, _c, uni = _world()

    def score(members, day, groups):
        v = [int(m[1:]) for m in members]
        return pd.DataFrame({"score": v, "status": "ok", "rev": [-x for x in v]}, index=list(members)).astype(
            {"score": float, "rev": float})
    out = lr.recipe_schedules(_recipe(sides=("rev",)), cal, uni, score)
    assert sorted(next(iter(out["schedules"]["rev"].values()))) == ["N00", "N01", "N02", "N03"]
    assert set(out["schedules"]) == {"trt", "rev", lr.POOL}


def test_flags_are_counted_among_ranked_names_only():
    cal, _n, _c, uni = _world()
    inner = _scorer(lambda m, d: int(m[1:]), bad={"N00"})

    def score(members, day, groups):
        f = inner(members, day, groups)
        f["guess"] = [m in ("N00", "N01") for m in members]
        return f
    out = lr.recipe_schedules(_recipe(flags=("guess",)), cal, uni, score)
    assert out["log"][0]["ranked_guess"] == 1


# --- coverage and the STOP ---------------------------------------------------

def _log(shares, eligible=100):
    return [{"signal_day": f"{y}-{m:02d}-28", "eligible": eligible, "ranked": int(round(s * eligible))}
            for y, ss in shares.items() for m, s in zip((3, 6, 9, 12), ss)]


def test_the_window_is_the_unbroken_run_of_usable_years_up_to_the_last_one():
    log = _log({2010: [.6] * 4, 2011: [.6, .6, .49, .6], 2012: [.5] * 4, 2013: [.7] * 4, 2014: [.7]})
    stop = lr.recipe_coverage(_recipe(min_years=3), log)["stop"]
    assert (stop["window_start"], stop["window_years"], stop["triggered"]) == ("2012-01-01", 3, False)
    stop = lr.recipe_coverage(_recipe(min_years=4), log)["stop"]
    assert stop["triggered"] is True and "3 usable years" in stop["reasons"][0]


def test_an_unusable_last_year_leaves_no_window():
    stop = lr.recipe_coverage(_recipe(), _log({2012: [.9] * 4, 2013: [.4]}))["stop"]
    assert stop["triggered"] is True and stop["window_start"] is None and stop["median_ranked"] is None


def test_the_window_never_starts_before_the_floor_and_a_gap_year_ends_it():
    r = _recipe(floor_year=2011)
    assert lr.recipe_coverage(r, _log({2010: [.9] * 4, 2011: [.9] * 4, 2012: [.9]}))["stop"]["window_start"] == "2011-01-01"
    assert lr.recipe_coverage(r, _log({2011: [.9] * 4, 2013: [.9] * 4}))["stop"]["window_start"] == "2013-01-01"


def test_a_signal_with_no_eligible_name_or_an_empty_log_is_never_usable():
    log = _log({2012: [.9] * 4}) + [{"signal_day": "2013-03-28", "eligible": 0, "ranked": 0}]
    assert lr.recipe_coverage(_recipe(), log)["stop"]["triggered"] is True
    assert lr.recipe_coverage(_recipe(), [])["stop"]["triggered"] is True


def test_too_few_ranked_names_stop_the_group():
    stop = lr.recipe_coverage(_recipe(min_ranked_median=61), _log({2012: [.6] * 4}))["stop"]
    assert stop["triggered"] is True and "60 names ranked" in stop["reasons"][0]


# --- books -------------------------------------------------------------------

def test_no_own_fill_before_the_window_and_the_read_starts_after_both_first_fills(cost):
    cal, _n, closes, uni = _world()
    r = _recipe()
    sch = lr.recipe_schedules(r, cal, uni, _scorer(lambda m, d: int(m[1:])))["schedules"]
    built = lr.build_recipe_books(r, closes, uni, sch, cost, "2011-01-01")
    first = min(built["schedules"]["trt"])
    assert first == cal[cal >= "2011-01-03"][0] and min(built["schedules"][lr.POOL]) == first
    assert built["comparison_start"] == cal[cal > first][0]
    assert set(built["books"]) == {"trt", lr.POOL, "equal_weight", "control"}
    assert built["books"]["equal_weight"].start < first  # the shared book uses the whole history


def test_every_book_pays_costs(cost):
    cal, _n, closes, uni = _world()
    r = _recipe()
    rng = np.random.default_rng(1)
    noise = {}
    sch = lr.recipe_schedules(r, cal, uni, _scorer(
        lambda m, d: noise.setdefault((m, d), rng.random())))["schedules"]
    built = lr.build_recipe_books(r, closes, uni, sch, cost, "2010-01-01")
    for arm in ("trt", lr.POOL):
        b = built["books"][arm]
        assert float(b.gross_returns.sum()) > float(b.returns.sum())


def test_later_scores_never_change_an_earlier_target():
    cal, _n, _c, uni = _world()
    cut = sorted(d for d in uni if d.month in (3, 6, 9, 12))[5]
    rng = np.random.default_rng(2)
    table = {(m, d): rng.random() for d in uni for m in uni[d]}
    other = {k: (v if k[1] <= cut else 1.0 - v) for k, v in table.items()}
    r = _recipe()
    a = lr.recipe_schedules(r, cal, uni, _scorer(lambda m, d: table[(m, d)]))["schedules"]
    b = lr.recipe_schedules(r, cal, uni, _scorer(lambda m, d: other[(m, d)]))["schedules"]
    early = [f for f in a["trt"] if f <= cal[cal.get_loc(cut) + 1]]
    assert len(early) == 6 and all(a["trt"][f] == b["trt"][f] for f in early)
    assert any(a["trt"][f] != b["trt"][f] for f in a["trt"] if f not in early)
