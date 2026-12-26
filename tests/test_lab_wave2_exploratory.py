"""Exploratory design-review additions to the wave-2 reads (L11 to L13; operator request 2026-12-21).

Four additions in each read's ``exploratory_design_review`` block, which decides nothing:
L13 with no split cutoff, lottery-null diagnostics (matched draws, gross guard), L13's
beta/alpha and alpha bootstrap, and L11 against an equal-weight book of its rankable names.
These tests pin that no guard, Holm family, gate, freeze check or decision reads the block, and
that the no-cutoff pair is lookahead-free from the raw earnings rows on. Synthetic data only:
no network, no real bars, no real return is read.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from scripts import lab_backtest as bt
from scripts import lab_guards
from scripts import lab_scheduler as ls
from tests._repo_walk import iter_repo_files
from validation import lab_books, lab_lottery

KEY = bt.EXPLORATORY_REVIEW_KEY


# ---------------------------------------------------------------------------
# The block is inert: nothing that decides reads it
# ---------------------------------------------------------------------------

def assert_block_is_inert(study: str, rep: dict, tmp_path: Path) -> None:
    """Guards (Holm and lottery), the freeze check and the scheduler's read summary are
    identical with the block removed or replaced by garbage."""
    assert KEY in rep and rep[KEY]["note"] == bt.EXPLORATORY_REVIEW_NOTE
    name = bt.STUDY_FILES[study]
    without = {k: v for k, v in rep.items() if k != KEY}
    garbage = {**copy.deepcopy(without), KEY: {"note": "x", "primary_read": {"d_t": {"p_better": 0.0}},
                                               "gate": {"x": {"error": "boom"}}}}
    outs = []
    for r in (rep, without, garbage):
        g = lab_guards.guard_report(tmp_path, current=(name, r))
        outs.append((json.dumps(bt._jsonable(g), sort_keys=True),
                     bt.wave2_freeze_problems(study, r), ls.read_summary(r)))
    assert outs[0] == outs[1] == outs[2]


@pytest.mark.repo_guard
def test_only_lab_backtest_names_the_block():
    # No guard, gate, scheduler, eligibility or API module reads the block by name.
    root = Path(__file__).resolve().parent.parent
    hits = []
    for path in iter_repo_files("*.py", root):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(("tests/", "legacy/")):
            continue
        if "exploratory_design_review" in path.read_text(encoding="utf-8", errors="ignore"):
            hits.append(rel)
    assert hits == ["scripts/lab_backtest.py"]


def assert_only_the_block_differs(normal: dict, broken: dict) -> None:
    """A read whose exploratory code raised equals the normal read in everything else."""
    a, b = ({k: v for k, v in r.items() if k != KEY} for r in (normal, broken))
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def raiser(message: str):
    def boom(*a, **k):
        raise RuntimeError(message)
    return boom


def unavailable(message: str) -> dict:
    return {"status": "unavailable", "reason": f"RuntimeError: {message}"}


# ---------------------------------------------------------------------------
# Isolation: an exploratory failure never reaches the registered read
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raises", [True, False])
def test_an_isolated_computation_cannot_change_its_inputs(raises, caplog):
    cal, group, _, _ = _null_books(table=[])
    data = {"adj_close": pd.DataFrame({"A": [1.0, 2.0]}), "names": ["A"], "nested": {"x": [1, {"y": 2}]}}
    before = copy.deepcopy(data)
    returns, holdings = group.returns.copy(), dict(group.holdings)

    def vandal(d, book, *, report):
        d["adj_close"].iloc[0, 0] = -9.0
        d["names"].append("Z")
        d["nested"]["x"][1]["y"] = -9
        book.returns.iloc[:] = -9.0
        book.holdings.clear()
        report["guard"]["status"] = "measured"
        if raises:
            raise ValueError("boom")
        return {"ok": 1}

    report = {"guard": {"status": "unavailable"}}
    out = bt.isolated_exploratory("vandal", vandal, data, group, report=report)
    assert out == ({"status": "unavailable", "reason": "ValueError: boom"} if raises else {"ok": 1})
    pd.testing.assert_frame_equal(data["adj_close"], before["adj_close"])
    assert data["names"] == ["A"] and data["nested"] == before["nested"]
    pd.testing.assert_series_equal(group.returns, returns)
    assert group.holdings == holdings and report == {"guard": {"status": "unavailable"}}
    logged = [r for r in caplog.records if "vandal" in r.getMessage()]
    assert bool(logged) is raises and all(r.exc_info for r in logged)


def test_a_result_that_cannot_be_frozen_is_unavailable():
    out = bt.isolated_exploratory("x", lambda: {"bad": object()})
    assert out["status"] == "unavailable" and out["reason"].startswith("TypeError: ")


# ---------------------------------------------------------------------------
# Item 2: lottery-null diagnostics
# ---------------------------------------------------------------------------

class _Cost:
    def calculate_cost(self, *a, **k):
        return {"total_bps": 5.0}


def _null_books(table=None, n=300, seed=3):
    cal = pd.bdate_range("2020-01-01", periods=n)
    rng = np.random.default_rng(seed)
    close = pd.DataFrame({s: 100 * np.exp(np.cumsum(rng.normal(0.0002, 0.01, n))) for s in "ABCD"}, index=cal)
    ew = lab_books.simulate_book("ew", close, {cal[1]: {s: 0.25 for s in "ABCD"}}, _Cost())
    group = lab_books.simulate_book("g", close, {cal[1]: {"A": 0.5, "B": 0.5}, cal[120]: {"C": 1.0}}, _Cost())
    table = table if table is not None else lab_lottery.draw_wave2_strategies()
    books = {}
    for i, st in enumerate(table):
        a, b = "ABCD"[i % 4], "ABCD"[(i + 1) % 4]
        books[st.id] = lab_books.simulate_book(st.id, close, {cal[1]: {a: 1.0}, cal[60 + i % 100]: {b: 1.0}},
                                               _Cost())
    return cal, group, ew, books


def test_matched_draws_and_the_gross_guard_on_the_registered_table():
    cal, group, ew, books = _null_books()
    alpha = lab_lottery.alpha_vs_equal_weight(group, ew, cal[1])
    block = bt.wave2_lottery_block(alpha, books, ew, cal[1])
    assert block["status"] == "measured"
    d = bt.wave2_lottery_diagnostics(group, ew, books, block, cal[1])
    m = d["matched_draws"]
    table = {st.id: st for st in lab_lottery.draw_wave2_strategies()}
    assert m["status"] == "measured" and m["n_draws_matched"] == 19 and m["n_draws_used"] == 19
    assert all(table[i].hold == 63 and table[i].top_n == 100 for i in m["ids"])
    vals = [block["alphas"][i] for i in m["ids"]]
    assert m["percentile_rank"] == lab_stats_rank(alpha, vals)
    g = d["gross_guard"]
    assert g["status"] == "measured" and g["n_measured"] == 200 and isinstance(g["passes"], bool)
    gross = [bt._gross_alpha_vs(b, ew, cal[1]) for b in books.values()]
    assert g["lottery_p90"] == pytest.approx(float(np.percentile(gross, 90)))
    # Costs differ from zero, so the gross alpha is not the net one.
    assert g["group_gross_alpha"] != pytest.approx(alpha)
    json.dumps(bt._jsonable(d), allow_nan=False)


def lab_stats_rank(v, sample):
    from validation import lab_stats

    return lab_stats.percentile_rank(v, sample)


def test_diagnostics_are_unavailable_with_a_reason_never_a_filler():
    few = lab_lottery.draw_wave2_strategies()[:40]
    cal, group, ew, books = _null_books(few)
    block = bt.wave2_lottery_block(0.01, books, ew, cal[1], strategies=few)
    assert block["status"] == "unavailable"                         # 40 draws, not 200
    d = bt.wave2_lottery_diagnostics(group, ew, books, block, cal[1])
    assert d["matched_draws"]["status"] == "unavailable" and "not measured" in d["matched_draws"]["reason"]
    assert d["matched_draws"]["percentile_rank"] is None
    assert d["gross_guard"]["status"] == "unavailable" and d["gross_guard"]["passes"] is None
    assert "registered table" in d["gross_guard"]["reason"]
    # No matched draw in the table at all.
    none = [st for st in few if not (st.hold == 63 and st.top_n == 100)]
    d = bt.wave2_lottery_diagnostics(group, ew, {s.id: books[s.id] for s in none},
                                     {**block, "strategies": {s.id: s.as_dict() for s in none}}, cal[1])
    assert "no draw with a 63-session hold" in d["matched_draws"]["reason"]
    d = bt.wave2_lottery_diagnostics(group, ew, books, block, None)
    assert d["gross_guard"]["reason"] == "unavailable: no comparison start"


# ---------------------------------------------------------------------------
# Item 1: L13 with no split cutoff is lookahead-free from the raw rows on
# ---------------------------------------------------------------------------

CAL = pd.bdate_range("2020-01-01", periods=200)
NAMES = ("A", "B", "C", "D", "E", "F")


def _row(date, sym, actual):
    return {"symbol": sym, "event_date": date, "eps_actual": actual, "eps_estimated": 0.9,
            "revenue_actual": 10.0, "revenue_estimated": 9.0}


def _inputs():
    rng = np.random.default_rng(11)
    px = pd.DataFrame({s: 100.0 * np.cumprod(1.0 + rng.normal(0, 0.01, len(CAL))) for s in (*NAMES, "SPY")},
                      index=CAL)
    data = {"adj_close": px, "raw_close": px.copy()}
    u = {"calendar": CAL, "universe": {pd.Timestamp("2019-12-31"): list(NAMES)}, "members": list(NAMES)}
    events = {s: [_row(str(CAL[k].date()), s, 1.0 + 0.01 * i) for i, k in enumerate(range(5, 190, 7))]
              for s in NAMES}
    return data, u, events


def _perturb(data, events, cut):
    """Every bar after ``cut`` scaled, a 2-for-1 split of A after ``cut`` (as-traded close
    halved, adjusted close unchanged), and every earnings row after ``cut`` changed: A's
    post-split EPS halved (an unadjusted history, which the registered check flags and cuts
    BEFORE the split, i.e. before ``cut``), others changed, dropped or added."""
    scale = np.ones(len(CAL))
    scale[cut + 1:] = np.linspace(0.4, 3.0, len(CAL) - cut - 1)
    adj = data["adj_close"].mul(scale, axis=0)
    raw = adj.copy()
    k = cut + 15
    raw.loc[CAL[k]:, "A"] = raw.loc[CAL[k]:, "A"] / 2.0
    out = {}
    for s, rows in events.items():
        new = []
        for r in rows:
            d = pd.Timestamp(r["event_date"])
            if d > CAL[cut]:
                if s == "A":
                    r = {**r, "eps_actual": r["eps_actual"] / 2.0 if d >= CAL[k] else r["eps_actual"]}
                elif s == "B":
                    continue
                else:
                    r = {**r, "eps_actual": -3.0}
            new.append(r)
        out[s] = new
    out["C"] = out["C"] + [_row(str(CAL[j].date()), "C", 2.0) for j in range(cut + 2, 199, 9)]
    return {"adj_close": adj, "raw_close": raw}, out


def _fills_upto(data, u, events, cut, cutoffs):
    if cutoffs:  # the registered path, for the mutation check
        inp = bt.l7_event_inputs(data, u, events, require_estimate=False)
        from validation import lab_announcement

        built = lab_announcement.l13_schedules(inp["event_set"].usable, data["adj_close"], u["universe"])
        flagged = inp["cutoffs"]
    else:
        nc = bt.l13_no_split_cutoff_schedules(data, u, events)
        built, flagged = nc["built"], nc["inputs"]["cutoffs"]
    fills = {arm: {d: b for d, b in sch.items() if d <= CAL[cut + 1]} for arm, sch in built["schedules"].items()}
    return fills, built, flagged


@pytest.mark.parametrize("cut", [80, 120])
def test_no_cutoff_pair_is_lookahead_free_from_the_raw_rows(cut):
    data, u, events = _inputs()
    data2, events2 = _perturb(data, events, cut)
    a, built_a, _ = _fills_upto(data, u, events, cut, cutoffs=False)
    b, built_b, flagged_b = _fills_upto(data2, u, events2, cut, cutoffs=False)
    assert "A" in flagged_b                     # the later split is flagged, but no event is cut
    assert a == b and any(a.values())           # every fill up to the session after the cutoff
    cm = _Cost()
    for arm in a:
        ra = lab_books.simulate_book(arm, data["adj_close"], built_a["schedules"][arm], cm).returns
        rb = lab_books.simulate_book(arm, data2["adj_close"], built_b["schedules"][arm], cm).returns
        np.testing.assert_array_equal(ra.iloc[:cut + 1].to_numpy(), rb.iloc[:cut + 1].to_numpy())


def test_the_registered_cutoff_fails_the_same_perturbation():
    # Mutation check: with the registered split cutoff the later split reaches back and drops A's
    # earlier events, so the same assertion fails: the test can see the lookahead it guards against.
    cut = 120
    data, u, events = _inputs()
    data2, events2 = _perturb(data, events, cut)
    a, _, _ = _fills_upto(data, u, events, cut, cutoffs=True)
    b, _, flagged = _fills_upto(data2, u, events2, cut, cutoffs=True)
    assert "A" in flagged and a != b
