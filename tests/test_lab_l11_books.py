"""Tests for paper lab L11's books (validation/lab_issuance.py::l11_schedules /
build_l11_books, scripts/lab_backtest.py::run_l11) and its scheduler wiring
(docs/experiments/l11_net_issuance.md, dated note of 2026-12-21, later).

Synthetic frames and hand-built ``companyfacts`` dicts only: no network, no
database, and never a real return."""
from __future__ import annotations

import copy
import json
import math
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from validation import lab_issuance as li
from validation import lab_lottery
from validation import lab_value

CAL = pd.bdate_range("2010-01-04", "2013-12-31")


def _pt(end, val, filed, accn=None):
    return {"end": end, "val": val, "filed": filed, "form": "10-K", "accn": accn or f"sh-{filed}"}


def _facts(growth, years=range(2009, 2014), namespace="dei"):
    """One cover-page count each February; shares grow by ``growth`` a year
    (a scalar, or a dict ``{year: growth since the year before}``)."""
    pts, v = [], 1e6
    for y in years:
        g = growth.get(y, 0.0) if isinstance(growth, dict) else growth
        if y != min(years):
            v *= math.exp(g)
        pts.append(_pt(f"{y}-02-01", v, f"{y}-02-14"))
    if namespace == "dei":
        return {"facts": {"dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": pts}}}}}
    return {"facts": {"us-gaap": {"CommonStockSharesOutstanding": {"units": {"shares": pts}}}}}


def _panel(names, cal=CAL):
    adj = pd.DataFrame(50.0, index=cal, columns=list(names))
    return adj.copy(), adj


def _signals(cal=CAL, start="2011-01-01"):
    from validation.lab_books import month_end_signal_days

    return month_end_signal_days(cal, months=li.REBALANCE_MONTHS, start=pd.Timestamp(start))


def _groups_by_sector(sector_of):
    by = {}
    for t, s in sector_of.items():
        if s:
            by.setdefault(s, []).append(t)
    return by


def _sched(facts, sector_of, names=None, signals=None, raw=None, adj=None, **kw):
    names = list(names or facts)
    r0, a0 = _panel(names)
    raw = r0 if raw is None else raw
    adj = a0 if adj is None else adj
    signals = signals or _signals()
    uni = {s: names for s in signals}
    return li.l11_schedules(raw, adj, uni, facts, sector_of, peer_groups_fn=_groups_by_sector, **kw)


# --- ranking, rounding and the band ------------------------------------------

def test_lowest_issuance_fifth_enters_per_group_and_opposite_tail_is_the_highest():
    # Ten names in one sector, issuance 0.00 .. 0.09: the lowest 20% is two names.
    facts = {f"A{i}": _facts(i / 100) for i in range(10)}
    out = _sched(facts, {n: "tech" for n in facts})
    first = min(out["schedules"]["low_issuance"])
    assert sorted(out["schedules"]["low_issuance"][first]) == ["A0", "A1"]
    assert sorted(out["schedules"]["high_issuance"][first]) == ["A8", "A9"]
    w = out["schedules"]["low_issuance"][first]
    assert sum(w.values()) == pytest.approx(1.0) and len(set(w.values())) == 1  # equal weight, fully invested


def test_a_held_name_stays_inside_the_40_percent_band_and_leaves_beyond_it():
    # A0 is lowest in 2011 (enters); in 2012 it drifts to rank 3 of 10 (inside 40%): held.
    # In 2013 it moves to rank 6 (beyond 40%): sold. A newcomer at rank 1 enters.
    facts = {f"A{i}": _facts({2010: i / 100, 2011: i / 100, 2012: i / 100, 2013: i / 100}) for i in range(10)}
    facts["A0"] = _facts({2010: -0.05, 2011: -0.05, 2012: 0.025, 2013: 0.055})
    sig = [pd.Timestamp("2011-03-31"), pd.Timestamp("2012-03-30"), pd.Timestamp("2013-03-28")]
    out = _sched(facts, {n: "tech" for n in facts}, signals=sig)
    fills = sorted(out["schedules"]["low_issuance"])
    held = [sorted(out["schedules"]["low_issuance"][f]) for f in fills]
    assert "A0" in held[0]
    assert "A0" in held[1] and len(held[1]) == 3  # entered pair (A1, A2) + A0 held in the band
    assert "A0" not in held[2]


def test_round_count_is_half_up_and_at_least_one_name_per_group():
    # Groups of 3 (20% = 0.6 -> 1), 7 (1.4 -> 1) and 8 (1.6 -> 2): every group places a name.
    sizes = {"g3": 3, "g7": 7, "g8": 8}
    facts, sector_of = {}, {}
    for g, n in sizes.items():
        for i in range(n):
            facts[f"{g}_{i}"] = _facts(i / 100)
            sector_of[f"{g}_{i}"] = g
    out = _sched(facts, sector_of)
    first = min(out["schedules"]["low_issuance"])
    held = out["schedules"]["low_issuance"][first]
    by_group = {g: sum(1 for n in held if n.startswith(g)) for g in sizes}
    assert by_group == {"g3": 1, "g7": 1, "g8": 2}
    assert [lab_value.round_count(0.2, n) for n in (3, 7, 8)] == [1, 1, 2]


def test_sector_mix_of_the_book_tracks_the_ranked_universe():
    # Two sectors of very different issuance levels: a pooled ranking would hold only
    # "util" (all buying back); within-group ranking keeps each sector's share.
    facts, sector_of = {}, {}
    for i in range(20):
        facts[f"T{i:02d}"] = _facts(0.10 + i / 1000)
        sector_of[f"T{i:02d}"] = "tech"
    for i in range(10):
        facts[f"U{i:02d}"] = _facts(-0.10 + i / 1000)
        sector_of[f"U{i:02d}"] = "util"
    out = _sched(facts, sector_of)
    for f, w in out["schedules"]["low_issuance"].items():
        tech = sum(1 for n in w if n.startswith("T"))
        util = sum(1 for n in w if n.startswith("U"))
        assert (tech, util) == (4, 2)  # 20% of 20 and 20% of 10: the universe's 2:1 mix
    row = out["log"][0]
    assert row["ranked"] == 30 and row["groups"] == 2 and row["held_low_issuance"] == 6


def test_unmeasured_names_are_never_ranked_or_held():
    facts = {f"A{i}": _facts(0.05 + i / 100) for i in range(8)}
    facts["NOFACTS"] = {}
    facts["FAILED"] = None
    facts["OUTLIER"] = _facts(-2.0)  # lowest of all, but |ln| > 1 is an artifact
    facts["THIN"] = {"facts": {"dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [
        _pt("2012-02-01", 1e3, "2012-02-14")]}}}}}  # no year-ago count, and a lowest-looking count
    facts["NOSECTOR"] = _facts(-0.5)
    sector_of = {n: "tech" for n in facts}
    sector_of["NOSECTOR"] = None
    out = _sched(facts, sector_of)
    ever = {n for sch in out["schedules"].values() for w in sch.values() for n in w}
    assert ever.isdisjoint({"NOFACTS", "FAILED", "OUTLIER", "THIN", "NOSECTOR"})
    assert all(r["outliers"] == 1 for r in out["log"])
    assert all(r["ranked"] == 8 for r in out["log"])


def test_us_gaap_fallback_names_are_counted_per_rebalance():
    facts = {f"A{i}": _facts(i / 100) for i in range(8)}
    facts["G0"] = _facts(-0.05, namespace="us-gaap")
    facts["G1"] = _facts(0.20, namespace="us-gaap")
    out = _sched(facts, {n: "tech" for n in facts})
    row = out["log"][0]
    assert row["us_gaap_fallback_ranked"] == 2
    assert row["us_gaap_fallback_held"] == 1  # G0, the lowest, is held


# --- point in time -------------------------------------------------------------

def _perturb_after(facts, day):
    out = copy.deepcopy(facts)
    if not out:
        return out
    for ns in out["facts"].values():
        for concept in ns.values():
            pts = concept["units"]["shares"]
            for p in pts:
                if pd.Timestamp(p["filed"]) > day:
                    p["val"] = p["val"] * 7.3  # a later filing rewritten
            pts.append(_pt("2012-11-01", 1.0, (day + pd.Timedelta(days=3)).strftime("%Y-%m-%d"), "late"))
            pts.append(_pt("2011-02-01", 5e9, (day + pd.Timedelta(days=20)).strftime("%Y-%m-%d"), "amend"))
    return out


def test_lookahead_perturbation_facts_and_bars_after_a_signal_leave_the_schedule_bit_identical():
    rng = np.random.default_rng(7)
    names = [f"A{i:02d}" for i in range(15)]
    facts = {n: _facts(float(rng.uniform(-0.2, 0.3))) for n in names}
    sector_of = {n: ("tech" if i % 2 else "util") for i, n in enumerate(names)}
    signals = _signals()
    cut = signals[4]  # 2012-03-30
    base = _sched(facts, sector_of, signals=signals)

    raw, adj = _panel(names)
    late = raw.index > cut
    noise = pd.DataFrame(rng.uniform(0.3, 3.0, size=(int(late.sum()), len(names))), index=raw.index[late],
                         columns=names)
    raw2 = raw.copy()
    raw2.loc[late] = raw.loc[late] * noise  # future fake "splits" in the as-traded closes
    adj2 = adj.copy()
    adj2.loc[late] = adj.loc[late] * noise.iloc[::-1].to_numpy()
    facts2 = {n: _perturb_after(f, cut) for n, f in facts.items()}
    again = _sched(facts2, sector_of, signals=signals, raw=raw2, adj=adj2)

    for tail in li.TAILS:
        keep = {f: w for f, w in base["schedules"][tail].items() if f <= cut + pd.offsets.BDay(1)}
        got = {f: w for f, w in again["schedules"][tail].items() if f <= cut + pd.offsets.BDay(1)}
        assert keep and got == keep
    n_before = sum(1 for r in base["log"] if pd.Timestamp(r["signal_day"]) <= cut)
    assert again["log"][:n_before] == base["log"][:n_before]
    # The perturbation does move later rebalances, so it is a real test.
    assert again["schedules"] != base["schedules"]


# --- comparison window -----------------------------------------------------------

def test_comparison_starts_the_session_after_the_first_fill_from_2010_holding_names():
    # The registered floor, 2010-01-01 (correction note of 2026-12-21): thin years are not dropped.
    cal = pd.bdate_range("2009-01-02", "2013-12-31")
    sched = {pd.Timestamp("2009-10-01"): {"A": 1.0}, pd.Timestamp("2010-01-04"): {},
             pd.Timestamp("2010-04-01"): {"B": 1.0}, pd.Timestamp("2012-04-02"): {"B": 1.0}}
    t0 = li.comparison_start(cal, sched, pd.Timestamp("2009-02-02"))
    assert t0 == pd.Timestamp("2010-04-02")
    # A control invested later still moves the start.
    assert li.comparison_start(cal, sched, pd.Timestamp("2012-06-01")) == pd.Timestamp("2012-06-04")
    assert li.comparison_start(cal, sched, None) is None
    assert li.comparison_start(cal, {pd.Timestamp("2009-01-05"): {"A": 1.0}}, pd.Timestamp("2009-02-02")) is None
    assert li.L11BookParams().study_start == "2010-01-01" and li.L11BookParams().registered_floor == "2010-01-01"


def test_window_from_coverage_reports_the_first_usable_year():
    rows = []
    for y, share in ((2010, 0.2), (2011, 0.45), (2012, 0.8), (2013, 0.85)):
        for m in ("03-31", "06-30", "09-30", "12-31"):
            rows.append({"signal_day": f"{y}-{m}", "members": 100, "measured": int(share * 100),
                         "ranked": int(share * 90), "with_sector": 90, "issuance_median": 0.0,
                         **{st: 0 for st in li.STATUSES if st != "ok"}, "ok": int(share * 100)})
    assert li.window_from_coverage(rows) == {"first_usable_year": 2012, "start_date": "2012-01-01"}
    assert li.window_from_coverage([]) == {"first_usable_year": None, "start_date": None}


def test_schedule_overlap_from_names_alone():
    a = {pd.Timestamp("2012-01-03"): {"A": 0.5, "B": 0.5}, pd.Timestamp("2012-04-02"): {"C": 1.0}}
    b = {pd.Timestamp("2012-01-03"): {"A": 1.0}, pd.Timestamp("2012-02-01"): {"C": 0.5, "D": 0.5}}
    out = li.schedule_overlap(a, b)
    assert out == {"fills_compared": 2, "mean_share_of_names_shared": pytest.approx(0.75)}
    assert li.schedule_overlap(a, {})["mean_share_of_names_shared"] is None


# --- runner (scripts/lab_backtest.py --study l11) ------------------------------

from tests.test_lab_backtest import N_NAMES, env  # noqa: E402,F401  (env is a fixture)
from tests.test_lab_backtest_coverage_studies import FakeIssuanceFacts, _main  # noqa: E402


class _Lenient(li.L11Params):
    """The fake bars cover 2012 to 2018 only, so the real STOP rule (8 usable
    years) would stop: the runner tests lower it. Never used on real data."""

    def __init__(self, **kw):
        super().__init__(**{"min_usable_years": 1, **kw})


@pytest.fixture()
def lenient(monkeypatch):
    monkeypatch.setattr(li, "L11Params", _Lenient)
    # Three registered strategies stand in for the 200: the guard must then be unavailable.
    few = lab_lottery.draw_wave2_strategies()[:3]
    from scripts import lab_backtest as bt

    real = bt.wave2_lottery_books
    monkeypatch.setattr(bt, "wave2_lottery_books", lambda *a, **k: real(*a, **{**k, "strategies": few}))


def _l11_read(env, *extra, **kw):  # noqa: F811
    kw.setdefault("value_facts_fetch", FakeIssuanceFacts())
    return _main(env, "l11", *extra, **kw)


def test_l11_read_report_shape_and_wave2_guards(env, capsys, lenient):  # noqa: F811
    code = _l11_read(env, "--json", "--no-gate")
    rep = json.loads(capsys.readouterr().out)
    assert code in (0, 2) and rep["study"] == "l11_net_issuance" and "coverage_only" not in rep
    assert rep["labels"] == {"treatment": "low_issuance", "control": "equal_weight"}
    assert rep["primary_read"]["metric"] == "raw_d_t" and rep["wave"] == "wave2"
    assert rep["comparison_start"] >= "2010-01-01" and rep["registered_start"] == "2010-01-01"
    assert "first_usable_year" in rep["window_recomputed"]
    # br029: the primary window is a rule, not a registered date, so the flag says whether the read's
    # first usable year is still the coverage pass's. No flag compares it with the 2010 floor.
    assert "window_matches_registered" not in rep and rep["coverage_pass_first_usable_year"] == 2012
    assert rep["window_matches_coverage_pass"] is (rep["window_recomputed"]["first_usable_year"] == 2012)
    assert {"low_issuance", "high_issuance", "equal_weight", "control"} == set(rep["arms"])
    ex = rep["exploratory"]
    for key in ("opposite_tail_high_issuance_vs_equal_weight", "low_issuance_vs_control",
                "beta_alpha_low_issuance_on_equal_weight", "beta_alpha_equal_weight_on_low_issuance",
                "name_turnover", "us_gaap_fallback_by_rebalance"):
        assert key in ex
    assert ex["overlap_with_l8_value"].startswith("not computed")
    # Operator, 2026-12-21: the primary window starts at the first usable year; the literal registered
    # start is read beside it in the same read.
    assert rep["primary_window_rule"].startswith("first usable year")
    assert rep["primary_floor"] == rep["window_recomputed"]["start_date"]
    assert rep["comparison_start"] >= rep["primary_floor"]
    assert rep["registered_comparison_start"] <= rep["comparison_start"]
    assert "d_t" in ex["from_registered_start"]
    lot = rep["guard_inputs"]["wave2_lottery"]
    assert lot["status"] == "unavailable" and lot["measurable"] is False and lot["n_strategies"] == 3
    assert "alphas" not in lot  # the guard reports alphas only when measured (3 draws stand in for 200)
    assert set(lot["strategies"]) == set(lot["turnover"]) and len(lot["strategies"]) == 3
    assert all(v is None or v >= 0 for v in lot["turnover"].values())
    assert lot["table"]["n_strategies"] == 3 and lot["table"]["table_registered"] is False
    assert len(lot["table"]["strategy_ids_sha256"]) == 16
    g = rep["guards"]
    assert g["wave"] == "wave2" and g["m"] == 3 and g["family"] == list(
        ("l11_net_issuance", "l12_residual_momentum", "l13_announcement_return"))
    assert g["groups"]["l11_net_issuance"]["lottery_status"] == "unavailable"
    assert rep["selection_log"] and "us_gaap_fallback_ranked" in rep["selection_log"][0]


@pytest.mark.parametrize("offset, expected", [(0, True), (1, False)])
def test_br029_the_window_flag_follows_the_reads_own_first_usable_year(env, capsys, lenient, monkeypatch,  # noqa: F811
                                                                     offset, expected):
    _l11_read(env, "--json", "--no-gate")
    year = json.loads(capsys.readouterr().out)["window_recomputed"]["first_usable_year"]
    monkeypatch.setattr(li, "COVERAGE_PASS_FIRST_USABLE_YEAR", year + offset)
    _l11_read(env, "--json", "--no-gate")
    rep = json.loads(capsys.readouterr().out)
    assert rep["window_matches_coverage_pass"] is expected
    assert rep["coverage_pass_first_usable_year"] == year + offset
    assert rep["primary_floor"] == f"{year}-01-01"  # a label only: it never moves the window


def test_br029_the_flag_is_unmeasured_without_a_usable_year():
    assert li.window_matches_coverage_pass({"first_usable_year": 2012}) is True
    assert li.window_matches_coverage_pass({"first_usable_year": 2013}) is False
    assert li.window_matches_coverage_pass({"first_usable_year": None}) is None


def test_l11_read_stops_before_any_return_when_the_stop_rule_fires(env, capsys, monkeypatch):  # noqa: F811
    from scripts import lab_backtest as bt
    from validation import lab_books

    def no_returns(*a, **k):
        raise AssertionError("a stopped group must not simulate a book")

    monkeypatch.setattr(lab_books, "simulate_book", no_returns)
    monkeypatch.setattr(bt, "compare", no_returns)
    code = _l11_read(env, "--json", "--no-gate")  # the real STOP rule: six fake years stop it
    rep = json.loads(capsys.readouterr().out)
    assert code in (0, 2) and rep["stop_rule"]["stop"] is True
    assert rep["primary_read"]["d_t"]["reason"].startswith("unavailable: the STOP rule")
    assert "arms" not in rep and "guard_inputs" not in rep


def test_l11_freeze_is_refused_on_a_failed_edgar_fetch(env, capsys, lenient):  # noqa: F811
    from scripts import lab_backtest as bt

    assert bt.FETCHED_INPUTS["l11"] == ("facts",)
    from tests.test_lab_backtest import FakeHarness
    from tests.test_lab_backtest_coverage_studies import _groups, _sectors

    argv = ["--study", "l11", "--end", "2018-06-30", "--db", str(env["db"]), "--exclude-file",
            str(env["exclude"]), "--output-dir", str(env["out"]), "--freeze", "--json"]
    code = bt.main(argv, fetch=env["fetch"], harness_cls=FakeHarness, sector_of=_sectors(),
                   peer_groups_fn=_groups, value_facts_fetch=FakeIssuanceFacts(fail={"S04"}))
    assert code == bt.FREEZE_REFUSED_EXIT
    assert not (env["out"] / "lab_studies" / "l11_net_issuance_backtest.json").exists()


def test_l11_text_read_prints(env, capsys, lenient):  # noqa: F811
    _l11_read(env, "--no-gate")
    out = capsys.readouterr().out
    assert "Primary d_t (low_issuance - equal_weight)" in out


# --- scheduler -----------------------------------------------------------------

def test_scheduler_drives_l11_on_the_from2005_bars_with_its_own_facts_cache(tmp_path):
    from scripts import lab_scheduler as ls

    assert "l11" in ls.GROUP_ORDER and ls.BARS_FAMILY["l11"] == "from2005"  # L13 follows it (2026-12-21)
    assert ls.EXTRA_CACHES["l11"] == ("--facts-cache", "l11_facts")
    assert ls.carries_own_lottery("l11") and not ls.carries_own_lottery("l8")
    ex = tmp_path / "exclude.txt"
    ex.write_text("XLE\n", encoding="utf-8")
    s = ls.Scheduler(output_dir=tmp_path, cache_dir=tmp_path / "c", exclude_file=ex,
                     candidates_reader=lambda: ["AAA", "SPY"])
    argv = s.argv("l11", datetime(2026, 12, 18).date())
    assert str(tmp_path / "c" / "from2005_bars_snapshot.pkl") in argv
    assert str(tmp_path / "c" / "l11_facts_2026-12-18.pkl") in argv


def test_l9_never_waits_for_a_wave2_read_and_wave2_freezes_without_l9s_start(tmp_path):
    from scripts import lab_scheduler as ls
    from tests.test_lab_scheduler import NOW, FakeRunner, _flag

    assert "l11_net_issuance" not in ls.bt.LOTTERY_GROUP_FILES
    out = tmp_path / "out"
    runner = FakeRunner(out)
    runner.fail = {"l9"}                                   # L9's coverage never freezes
    ls.Scheduler(output_dir=out, cache_dir=tmp_path / "cache", now_utc=NOW, runner=runner,
                 candidates_reader=lambda: ["AAA", "BBB"]).run_pass()
    name = "l11_net_issuance"
    assert (out / "lab_studies" / f"{name}_backtest.json").exists()
    assert (out / "lab_studies" / f"{name}_note.md").exists()
    assert not (out / "lab_studies" / "l9_windows" / f"{name}.json").exists()
    read = [c for c in runner.calls if _flag(c, "--study") == "l11" and "--freeze" in c]
    assert len(read) == 1 and "--guard-window-start" not in read[0]
    assert _flag(read[0], "--facts-cache").endswith("l11_facts_2026-11-27.pkl")
    log = [json.loads(x) for x in (out / "lab_studies" / ls.LOG_FILE).read_text().splitlines()]
    w2 = [x["wave2_guards"] for x in log if "wave2_guards" in x and x["trigger"].startswith(name)]
    assert len(w2) == 1 and w2[0]["m"] == 3 and name in w2[0]["groups"]
    assert not (out / "lab_studies" / "l1_momentum_backtest.json").exists()   # wave 1 still waits for L9


def test_l11_read_with_the_gate_gates_both_arms(env, capsys, lenient):  # noqa: F811
    from tests.test_lab_backtest import FakeHarness

    FakeHarness.instances.clear()
    _l11_read(env, "--json", harness_cls=FakeHarness)
    rep = json.loads(capsys.readouterr().out)
    assert set(rep["gate"]) == {"low_issuance", "equal_weight"}


def test_wave2_lottery_books_are_the_registered_200_by_default(env, monkeypatch):  # noqa: F811
    # The default path (no injected strategies) builds exactly R01..R200, so the
    # guard's id check can pass; synthetic bars, and the books are never read here.
    from scripts import lab_backtest as bt
    from validation import lab_books

    calls = []
    monkeypatch.setattr(lab_books, "simulate_book", lambda name, *a, **k: calls.append(name) or name)
    cal = pd.bdate_range("2015-01-01", "2016-12-30")
    cols = ["A", "B", "C"]
    px = pd.DataFrame(10.0, index=cal, columns=cols)
    data = {"adj_close": px, "raw_close": px, "raw_volume": px * 1e6}
    books = bt.wave2_lottery_books(data, {"calendar": cal, "universe": {cal[300]: tuple(cols)}}, cost_model=None)
    ids = {s.id for s in lab_lottery.draw_wave2_strategies()}
    assert set(books) == ids and len(ids) == lab_lottery.WAVE2_N_STRATEGIES and sorted(calls) == sorted(ids)


def test_wave2_table_provenance_recognises_only_the_registered_table():
    from scripts import lab_backtest as bt

    ids = [s.id for s in lab_lottery.draw_wave2_strategies()]
    full = bt.wave2_table_provenance(reversed(ids))      # order never matters
    assert full["n_strategies"] == 200 and full["table_registered"] is True
    assert full == bt.wave2_table_provenance(ids)
    assert bt.wave2_table_provenance(ids[:-1])["table_registered"] is False
    assert bt.wave2_table_provenance(ids[:-1] + ["R999"])["table_registered"] is False
    assert bt.wave2_table_provenance(ids[:-1] + ["R999"])["strategy_ids_sha256"] != full["strategy_ids_sha256"]


def test_wave2_lottery_block_keeps_provenance_alphas_specs_and_turnover(monkeypatch):
    # Freeze safety (2026-12-21): the 200 draw alphas are kept in the frozen read (they were dropped),
    # with each draw's spec and mean turnover per fill, so the null can be audited later.
    from scripts import lab_backtest as bt

    table = lab_lottery.draw_wave2_strategies()
    ids = [s.id for s in table]
    books = {i: object() for i in ids}
    fake = {"status": "measured", "measurable": True, "alphas": {i: 0.0 for i in ids}, "lottery_p90": 0.0}
    monkeypatch.setattr(bt.lab_lottery, "wave2_lottery_guard", lambda *a, **k: dict(fake))
    block = bt.wave2_lottery_block(0.1, books, object(), pd.Timestamp("2012-01-03"))
    assert block["alphas"] == {i: 0.0 for i in ids} and block["table"]["table_registered"] is True
    assert block["strategies"]["R01"] == table[0].as_dict() and set(block["strategies"]) == set(ids)
    assert block["turnover"] == {i: None for i in ids}  # no turnover series on these stand-ins


def test_a_failed_200_book_build_errors_and_never_freezes(env, capsys, lenient, monkeypatch):  # noqa: F811
    from scripts import lab_backtest as bt
    from tests.test_lab_backtest import FakeHarness
    from tests.test_lab_backtest_coverage_studies import _groups, _sectors

    def boom(*a, **k):
        raise RuntimeError("lottery build failed")

    monkeypatch.setattr(bt, "wave2_lottery_books", boom)
    argv = ["--study", "l11", "--end", "2018-06-30", "--db", str(env["db"]), "--exclude-file",
            str(env["exclude"]), "--output-dir", str(env["out"]), "--freeze", "--json"]
    code = bt.main(argv, fetch=env["fetch"], harness_cls=FakeHarness, sector_of=_sectors(),
                   peer_groups_fn=_groups, value_facts_fetch=FakeIssuanceFacts())
    assert code == 1
    assert not (env["out"] / "lab_studies" / "l11_net_issuance_backtest.json").exists()


# --- exploratory design-review block (operator request 2026-12-21; decides nothing) ---

def test_rankable_schedule_is_equal_weight_over_every_ranked_name():
    facts = {f"A{i}": _facts(i / 100) for i in range(10)}
    facts["Z0"] = None                                     # unmeasured: never in the rankable book
    sector_of = {n: "tech" for n in facts}
    sector_of["A9"] = None                                 # no sector label: not ranked either
    out = _sched(facts, sector_of)
    first = min(out["rankable_schedule"])
    w = out["rankable_schedule"][first]
    assert sorted(w) == [f"A{i}" for i in range(9)]
    assert len(set(w.values())) == 1 and sum(w.values()) == pytest.approx(1.0)
    assert set(out["rankable_schedule"]) == set(out["schedules"]["low_issuance"])   # same fill days
    assert set(out["schedules"]) == set(li.TAILS)          # the registered tails are unchanged


def test_l11_read_carries_the_exploratory_block_and_nothing_reads_it(env, capsys, lenient, tmp_path):  # noqa: F811
    from tests.test_lab_wave2_exploratory import assert_block_is_inert

    _l11_read(env, "--json", "--no-gate")
    rep = json.loads(capsys.readouterr().out)
    blk = rep["exploratory_design_review"]
    rk = blk["low_issuance_vs_rankable_equal_weight"]
    assert rk["from_comparison_start"]["d_t"].get("n", 0) > 0 and rk["from_2012_start"] >= "2012-01-01"
    if rk["from_2012_start"] == rep["comparison_start"]:
        assert rk["from_2012"] == {"same_as": "from_comparison_start"}   # never a duplicate read
    else:
        assert rk["from_2012"]["d_t"]["n"] > 0 and rk["from_2012"]["d_t"]["start"] >= "2012-01-01"
    # The registered (2010 floor) start is read only when it is a different window; here it is the same one.
    assert rep["registered_comparison_start"] == rep["comparison_start"]
    assert rk["from_registered_start"] == {"same_as": "from_comparison_start"}
    assert "rankable_equal_weight" not in rep["arms"]      # not an arm of the read
    diag = blk["lottery_null_diagnostics"]
    assert diag["matched_draws"]["status"] == "unavailable"   # three draws stand in for the 200
    assert diag["gross_guard"]["status"] == "unavailable"
    assert_block_is_inert("l11", rep, tmp_path)


def test_l11_rankable_block_reads_an_earlier_registered_start_separately():
    from scripts import lab_backtest as bt
    from tests.test_lab_wave2_exploratory import _Cost

    cal = pd.bdate_range("2010-01-01", "2013-12-31")
    rng = np.random.default_rng(5)
    px = pd.DataFrame({s: 100 * np.exp(np.cumsum(rng.normal(0, 0.01, len(cal)))) for s in "AB"}, index=cal)
    low = px["A"].pct_change().fillna(0.0)
    t_reg, t0 = cal[5], pd.Timestamp("2011-01-03")
    blk = bt.l11_rankable_block(px, px, {cal[1]: {"A": 0.5, "B": 0.5}}, low, _Cost(), t0, t_reg, n_draws=50)
    assert blk["from_comparison_start"]["d_t"]["start"] == "2011-01-03"
    assert blk["from_registered_start"]["d_t"]["start"] == str(t_reg.date())
    assert blk["from_registered_start"]["d_t"]["n"] > blk["from_comparison_start"]["d_t"]["n"]
    assert blk["from_2012"]["d_t"]["start"] == "2012-01-02" and blk["from_2012_start"] == "2012-01-01"
    none = bt.l11_rankable_block(px, px, {cal[1]: {"A": 1.0}}, low, _Cost(), t0, None, n_draws=50)
    assert "no registered-start fill" in none["from_registered_start"]["d_t"]["reason"]


def test_l11_exploratory_failures_leave_the_read_identical(env, capsys, lenient, monkeypatch, tmp_path):  # noqa: F811
    from scripts import lab_backtest as bt
    from tests import test_lab_wave2_exploratory as wx
    from tests.test_lab_backtest import FakeHarness

    code = _l11_read(env, "--json", harness_cls=FakeHarness)
    normal = json.loads(capsys.readouterr().out)
    monkeypatch.setattr(bt, "wave2_lottery_diagnostics", wx.raiser("diag"))
    monkeypatch.setattr(bt, "l11_rankable_block", wx.raiser("rankable"))
    assert _l11_read(env, "--json", harness_cls=FakeHarness) == code
    broken = json.loads(capsys.readouterr().out)
    wx.assert_only_the_block_differs(normal, broken)
    assert set(normal["gate"]) == {"low_issuance", "equal_weight"}
    assert broken[wx.KEY]["lottery_null_diagnostics"] == wx.unavailable("diag")
    assert broken[wx.KEY]["low_issuance_vs_rankable_equal_weight"] == wx.unavailable("rankable")
    wx.assert_block_is_inert("l11", broken, tmp_path)
