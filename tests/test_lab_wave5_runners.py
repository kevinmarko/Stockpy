"""Wave 5's runners (L18 to L20, registered 2026-12-26): coverage, the read, STOP, freeze, refusals,
lookahead and the scheduler.

``run_wave5`` in ``scripts/lab_backtest.py`` on ``validation/lab_recipe.py``. Everything here is
synthetic (random walks and made-up ``companyfacts``): no network, no real bar, no real read. The
registered thresholds need years of hundreds of names, so ``small`` lowers them for 30 fake names.
The wave-3 helpers this follows are in ``tests/test_lab_wave3_runners.py``.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from execution.cost_model import TieredCostModel
from scripts import lab_backtest as bt
from scripts import lab_guards as lg
from scripts import lab_scheduler as ls
from tests import test_lab_wave2_exploratory as wx
from tests.test_lab_backtest import N_NAMES, FakeFetch, FakeHarness, _make_db
from tests.test_lab_scheduler import FakeRunner, _flag
from tests.test_lab_wave3_runners import RETURN_WORDS, _keys, few_draws, measured  # noqa: F401  (fixtures)

WAVE5 = {"l18": "l18_cash_profitability", "l19": "l19_volume_trend", "l20": "l20_profitable_low_issuance"}
TREATMENT = {"l18": "cash_profitable", "l19": "falling_volume", "l20": "profitable_low_issuance"}
POOL = "ranked_pool"
STUDIES = tuple(WAVE5)
NAMES = [f"S{i:02d}" for i in range(N_NAMES)]
#: 24 names in three sectors of 8, then 3 financials and 3 real-estate names.
SECTORS = {n: ("Financial Services" if 24 <= i < 27 else "Real Estate" if i >= 27 else f"sec{i % 3}")
           for i, n in enumerate(NAMES)}
FINANCIALS = set(NAMES[24:])
START, END = "2005-01-03", "2009-12-18"
PERIODS = len(pd.bdate_range(START, END))
REGISTERED = dict(bt.WAVE5_RECIPES)
REAL_UNIVERSE = bt.price_universe
REAL_SCORER = bt._wave5_scorer


class Bars(FakeFetch):
    """``FakeFetch`` at 100 times the price, so no random walk falls under the universe's $5 floor."""

    def __call__(self, *args):
        return {s: f.assign(**{c: f[c] * 100 for c in ("Open", "High", "Low", "Close")})
                for s, f in super().__call__(*args).items()}


# ---------------------------------------------------------------------------
# Synthetic companyfacts
# ---------------------------------------------------------------------------

def _companyfacts(sym):
    """Fiscal years 2002 to 2009 (filed the next February) and one share count a year."""
    rng = np.random.default_rng(1000 + NAMES.index(sym))
    flows = {"GrossProfit": [], "SellingGeneralAndAdministrativeExpense": []}
    balances = {t: [] for t in ("Assets", "AccountsReceivableNetCurrent", "AccountsPayableCurrent")}
    for y in range(2002, 2010):
        base = {"filed": f"{y + 1}-02-15", "form": "10-K", "end": f"{y}-12-31"}
        for tag, lo, hi in (("GrossProfit", 200, 600), ("SellingGeneralAndAdministrativeExpense", 50, 150)):
            flows[tag].append({**base, "start": f"{y}-01-01", "val": float(rng.uniform(lo, hi))})
        for tag, lo, hi in (("Assets", 900, 2000), ("AccountsReceivableNetCurrent", 50, 120),
                            ("AccountsPayableCurrent", 40, 100)):
            balances[tag].append({**base, "val": float(rng.uniform(lo, hi))})
    shares, count = [], 1e6
    for y in range(2003, 2011):
        count *= float(rng.uniform(0.9, 1.12))
        shares.append({"end": f"{y}-02-05", "filed": f"{y}-02-15", "val": count, "form": "10-K", "accn": f"a{y}"})
    return {"facts": {"us-gaap": {t: {"units": {"USD": p}} for t, p in {**flows, **balances}.items()},
                      "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": shares}}}}}


class Facts:
    """An EDGAR fetch. ``fail`` symbols return None, ``empty`` ones ``{}``."""

    def __init__(self, fail=(), empty=()):
        self.fail, self.empty, self.calls = set(fail), set(empty), []

    def __call__(self, sym):
        self.calls.append(sym)
        return None if sym in self.fail else {} if sym in self.empty else _companyfacts(sym)


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

@pytest.fixture()
def w5(tmp_path):
    fetch = Bars(start=START, periods=PERIODS)
    exclude = tmp_path / "exclude.txt"
    exclude.write_text("SPY\nQQQ\n", encoding="utf-8")
    FakeHarness.instances = []
    return {"tmp": tmp_path, "db": _make_db(tmp_path / "q.db", NAMES + ["SPY", "QQQ"], fetch.cal), "fetch": fetch,
            "exclude": exclude, "out": tmp_path / "out", "facts": Facts()}


@pytest.fixture()
def full_universe(monkeypatch):
    """All 30 names, never short: a STOP on a short universe is not final."""
    monkeypatch.setattr(bt, "L19_MIN_SPLITS", 0)  # the panel has no split; the check has its own tests
    monkeypatch.setattr(bt, "price_universe",
                        lambda data, ex, sha: REAL_UNIVERSE(data, ex, sha, rule=bt.UniverseRule(size=N_NAMES)))


@pytest.fixture()
def small(monkeypatch, full_universe):
    """Thresholds a 30-name, 5-year panel can meet, a 30-name universe and a one-year share gap."""
    for study, recipe in REGISTERED.items():
        monkeypatch.setitem(bt.WAVE5_RECIPES, study,
                            replace(recipe, floor_year=2005, min_years=1, min_ranked_median=5))
    params = bt.lab_profitable_issuance.L20Params
    monkeypatch.setattr(bt.lab_profitable_issuance, "L20Params",
                        lambda: params(old_min_gap_days=300, old_max_gap_days=430))


def _argv(w5, study, *extra, end=END):
    argv = ["--study", study, "--end", end, "--db", str(w5["db"]), "--exclude-file", str(w5["exclude"]),
            "--output-dir", str(w5["out"]), *extra]
    if "--freeze" not in extra:
        argv += ["--n-draws", "200"]
    return argv


def _run(w5, study, *extra, end=END, **kw):
    kw.setdefault("value_facts_fetch", w5["facts"])
    kw.setdefault("sector_of", SECTORS)
    kw.setdefault("fetch", w5["fetch"])
    return bt.main(_argv(w5, study, "--json", *extra, end=end), harness_cls=FakeHarness, **kw)


def _json(capsys):
    return json.loads(capsys.readouterr().out)


def _frozen(w5, study):
    return lg.frozen_path(w5["out"], WAVE5[study])


def _cover(w5, study, *extra, **kw):
    """Freeze ``study``'s coverage pass, as the scheduler does before any read."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert _run(w5, study, "--coverage-only", *extra, **kw) in (0, 2)
    rep = json.loads(buf.getvalue())
    path = lg.coverage_path(w5["out"], WAVE5[study])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"study": WAVE5[study], "frozen_at": "t", "end": END, "short_rebalances": 0,
                                "report": rep}))
    return rep


def _no_books(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a book was simulated")

    for mod in (bt.lab_recipe, bt.lab_books, bt.lab_price_books, bt.lab_lottery):
        if hasattr(mod, "simulate_book"):
            monkeypatch.setattr(mod, "simulate_book", boom)


def _return_keys(obj):
    keys = set(_keys(obj)) - {"symbols_with_return_bars"}  # a count of names in the shared data block
    return sorted(k for k in keys
                  if "d_t" == k.lower() or any(w == k.lower() or (len(w) > 4 and w in k.lower())
                                               for w in RETURN_WORDS))


# ---------------------------------------------------------------------------
# Coverage
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("study", STUDIES)
def test_coverage_counts_only_simulates_nothing_and_holds_no_return(w5, small, capsys, monkeypatch, study):
    _no_books(monkeypatch)
    assert _run(w5, study, "--coverage-only") == 0
    rep = _json(capsys)
    assert rep["coverage_only"] is True and rep["study"] == WAVE5[study] and rep["wave"] == 5
    assert rep["labels"] == {"treatment": TREATMENT[study], "control": POOL}
    assert FakeHarness.instances == []
    assert rep["stop"]["triggered"] is False and rep["stop"]["reasons"] == []
    assert study != "l19" or rep["stop"]["window_start"] == "2008-01-01"
    assert rep["stop"]["window_start"] >= "2005-01-01"
    assert _return_keys(rep) == []
    rows = rep["wave3_coverage"]["by_signal"]
    assert rows and max(r["ranked"] for r in rows) > 0
    last = rows[-1]
    assert last["members"] == 30
    if study == "l19":
        assert last["eligible"] == 30 and "sector_map" not in rep and "sectors" not in rep and w5["facts"].calls == []
    else:
        # Financial Services and Real Estate leave the denominator.
        assert last["eligible"] == 24 and last["ranked"] == 24 and rep["sector_map"]["n_symbols"] == 30
        assert sorted(w5["facts"].calls) == NAMES
    if study == "l18":  # "how often zeros and the G&A-only fallback are used is reported"
        assert last["ranked_zero_inventory"] == 24 and last["ranked_ga_only"] == 0


def test_coverage_keeps_unlabelled_names_in_the_denominator(w5, small, capsys):
    labels = {k: v for k, v in SECTORS.items() if k not in ("S00", "S01")}
    _run(w5, "l18", "--coverage-only", sector_of=labels)
    last = _json(capsys)["wave3_coverage"]["by_signal"][-1]
    assert last["eligible"] == 24 and last["ranked"] == 22


@pytest.mark.parametrize("study", STUDIES)
def test_coverage_text_names_the_window_and_the_stop_rule(w5, small, capsys, study):
    assert bt.main(_argv(w5, study, "--coverage-only"), fetch=w5["fetch"], value_facts_fetch=w5["facts"],
                   sector_of=SECTORS) == 0
    out = capsys.readouterr().out
    assert "no return computed" in out and "Registered window starts: 200" in out
    assert "STOP rule: not triggered" in out and "Sharpe" not in out and "d_t" not in out


# ---------------------------------------------------------------------------
# The read
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("study", STUDIES)
def test_the_read_has_the_raw_primary_both_gates_the_lottery_and_every_registered_item(w5, small, few_draws,
                                                                                       capsys, study):
    assert _run(w5, study) in (0, 2)
    rep = _json(capsys)
    trt = TREATMENT[study]
    assert rep["wave"] == 5 and rep["labels"] == {"treatment": trt, "control": POOL}
    assert rep["primary"].startswith(f"d_t = {trt} - {POOL}")
    assert rep["primary_read"]["metric"] == "raw_d_t" and np.isfinite(rep["primary_read"]["d_t"]["p_better"])
    assert rep["comparison_start"] >= rep["stop"]["window_start"] and rep["stop"]["triggered"] is False
    assert set(rep["gate"]) == {trt, POOL} and len(FakeHarness.instances) == 2
    assert set(rep["arms"]) >= {trt, POOL, "equal_weight", "control"}
    ex = rep["exploratory"]
    want = {"gross_d_t", "turnover", f"beta_alpha_{trt}_on_{POOL}", f"beta_alpha_{trt}_on_equal_weight",
            f"beta_alpha_{trt}_on_random",
            *(f"{a}_vs_{r}" for a in (trt, POOL) for r in ("equal_weight", "control"))}
    if study == "l20":
        want |= {f"profitable_alone_vs_{POOL}", f"low_issuance_alone_vs_{POOL}"}
    assert want == set(ex)
    assert [k for k, v in ex.items() if isinstance(v, dict) and v.get("status") == "unavailable"] == []
    assert set(ex["turnover"]) == {trt, POOL}
    if study == "l20":
        for side in ("profitable", "low_issuance"):
            assert np.isfinite(ex[f"{side}_alone_vs_{POOL}"]["net"]["d_t"]["p_better"])
    assert "d_t" in rep["subperiod_2015"] or rep["subperiod_2015"]["status"] == "unavailable"
    assert rep["guard_inputs"]["wave2_lottery"]["metric"] == "alpha_vs_equal_weight"
    assert "lottery_null_diagnostics" in rep[bt.EXPLORATORY_REVIEW_KEY]
    assert rep["released_failed_symbols"] == [] if study != "l19" else "released_failed_symbols" not in rep
    text = "\n".join(lg.guard_lines(rep["guards"]))
    assert lg.FAMILY_BOUNDS["wave5"] in text and lg.BOUNDS_LINE not in text
    assert rep["guards"]["wave"] == "wave5" and rep["guards"]["m"] == 3


@pytest.mark.parametrize("study", ("l18", "l20"))
def test_l18_and_l20_never_hold_a_financial_or_real_estate_name(w5, small, monkeypatch, study):
    built = _built(study, _panel(), monkeypatch)
    for arm in (TREATMENT[study], POOL):
        held = set().union(*(set(w) for w in built["schedules"][arm].values()))
        assert held and not held & FINANCIALS


@pytest.mark.parametrize("study", STUDIES)
def test_the_read_prints_as_text_with_wave_5s_bounds_line(w5, small, few_draws, capsys, study):
    assert bt.main(_argv(w5, study), fetch=w5["fetch"], harness_cls=FakeHarness, value_facts_fetch=w5["facts"],
                   sector_of=SECTORS) in (0, 2)
    out = capsys.readouterr().out
    assert f"d_t ({TREATMENT[study]} - {POOL})" in out and lg.FAMILY_BOUNDS["wave5"] in out


@pytest.mark.parametrize("study", STUDIES)
def test_a_failing_exploratory_item_changes_nothing_else_and_the_block_is_inert(w5, small, few_draws, capsys,
                                                                               monkeypatch, study):
    _run(w5, study)
    normal = _json(capsys)
    wx.assert_block_is_inert(study, normal, w5["tmp"])
    monkeypatch.setattr(bt, "_arm_turnover", wx.raiser("turnover"))
    monkeypatch.setattr(bt, "wave2_lottery_diagnostics", wx.raiser("diag"))
    _run(w5, study)
    broken = _json(capsys)
    assert broken["exploratory"].pop("turnover") == {a: wx.unavailable("turnover") for a in (TREATMENT[study], POOL)}
    assert broken[bt.EXPLORATORY_REVIEW_KEY]["lottery_null_diagnostics"] == wx.unavailable("diag")
    normal["exploratory"].pop("turnover")
    wx.assert_only_the_block_differs(normal, broken)


# ---------------------------------------------------------------------------
# STOP
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("study", STUDIES)
def test_a_stopped_group_simulates_nothing_is_never_frozen_and_counts_p_1(w5, full_universe, capsys, monkeypatch,
                                                                          study):
    # The registered thresholds: 30 names over five years stop every group.
    _no_books(monkeypatch)
    _run(w5, study)
    rep = _json(capsys)
    assert rep["stop"]["triggered"] is True and rep["stop"]["reasons"]
    assert rep["comparison_start"] is None and rep["primary_read"]["d_t"].get("p_better") is None
    assert "STOP rule" in rep["primary_read"]["d_t"]["reason"]
    assert "gate" not in rep and "guard_inputs" not in rep and "arms" not in rep and FakeHarness.instances == []
    _cover(w5, study)
    assert _run(w5, study, "--freeze", fetch=wx.raiser("bars were loaded")) == bt.FREEZE_REFUSED_EXIT
    assert "triggered the STOP rule" in capsys.readouterr().err
    assert not _frozen(w5, study).exists()
    g = lg.guard_report(w5["out"], family="wave5")
    assert g["m"] == 3 and g["stopped"] == [WAVE5[study]] and g["n_read"] == 0 and g["holm_final"] is False
    assert "stopped by its coverage STOP rule" in "\n".join(lg.guard_lines(g))


def test_all_three_stopped_is_a_final_family_of_p_1(tmp_path):
    for name in WAVE5.values():
        path = lg.coverage_path(tmp_path, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"report": {"stop": {"triggered": True, "reasons": ["x"]}}, "frozen_at": "t"}))
    g = lg.guard_report(tmp_path, family="wave5")
    assert g["m"] == 3 and g["n_read"] == 0 and g["holm_final"] is True and len(g["stopped"]) == 3


# ---------------------------------------------------------------------------
# Freeze
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("study", STUDIES)
def test_a_clean_read_freezes_once_and_a_second_run_prints_it(w5, small, measured, capsys, monkeypatch, study):
    _cover(w5, study)
    built = []
    monkeypatch.setattr(bt, "_wave5_scorer", lambda *a: built.append(1) or REAL_SCORER(*a))
    assert _run(w5, study, "--freeze") == 0
    assert built == [1]  # the coverage recheck and the read share one scoring pass
    before = _frozen(w5, study).read_bytes()
    capsys.readouterr()
    assert _run(w5, study, "--freeze", fetch=wx.raiser("bars were loaded")) == 0
    assert _frozen(w5, study).read_bytes() == before and built == [1]
    assert json.loads(capsys.readouterr().out)["study"] == WAVE5[study]
    g = lg.guard_report(w5["out"], family="wave5")
    assert g["n_read"] == 1 and g["m"] == 3


@pytest.mark.parametrize("study", STUDIES)
def test_three_draws_or_an_errored_gate_are_not_frozen(w5, small, few_draws, capsys, monkeypatch, study):
    _cover(w5, study)
    assert _run(w5, study, "--freeze") == bt.FREEZE_REFUSED_EXIT
    assert any("lottery" in r for r in _json(capsys)["reasons"])
    monkeypatch.setattr(FakeHarness, "run", wx.raiser("disk full"))
    assert _run(w5, study, "--freeze") == bt.FREEZE_REFUSED_EXIT
    assert any("errored" in r for r in _json(capsys)["reasons"])
    assert not _frozen(w5, study).exists()


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("study", ("l18", "l20"))
@pytest.mark.parametrize("kw,needle", [
    ({"value_facts_fetch": Facts(fail={"S03"})}, "facts: 1 of 30 fetches failed (S03)"),
    ({"value_facts_fetch": Facts(empty=NAMES)}, "no name has a single vendor row"),
    ({"value_facts_fetch": Facts(empty=NAMES[10:])}, "below the 50% sanity floor"),
    ({"sector_of": {}}, "sector map is empty"),
])
def test_broken_inputs_refuse_the_coverage_and_the_freeze(w5, small, capsys, monkeypatch, study, kw, needle):
    _no_books(monkeypatch)
    assert _run(w5, study, "--coverage-only", **kw) == bt.FREEZE_REFUSED_EXIT
    out = _json(capsys)
    assert out["coverage_refused"] is True and any(needle in r for r in out["reasons"]), out["reasons"]
    if "failed" in needle:
        assert out["failed_symbols"] == ["S03"]
    _cover(w5, study)  # a good coverage is on file; the read's own inputs are the broken ones
    assert _run(w5, study, "--freeze", **kw) == bt.FREEZE_REFUSED_EXIT
    out = _json(capsys)
    assert out["freeze_refused"] is True and not _frozen(w5, study).exists()
    if "failed" in needle:
        assert out["fetch"]["facts"]["failed_symbols"] == ["S03"]
    else:
        assert any(needle in r for r in out["reasons"]), out["reasons"]


def test_more_than_one_percent_of_names_in_error_refuses_and_exactly_one_does_not():
    def report(*rows):
        return {"wave3_coverage": {"by_signal": [
            {"signal_day": f"2008-0{i + 1}-28", "eligible": e, "status_error": n} for i, (e, n) in enumerate(rows)]}}

    assert bt.WAVE5_MAX_ERROR_SHARE == 0.01
    assert bt.wave5_error_problems(report((100, 1), (200, 2), (0, 0))) == []
    out = bt.wave5_error_problems(report((100, 1), (100, 2), (100, 5)))
    assert len(out) == 1 and "5 of 100" in out[0] and "2008-03-28" in out[0] and "2 signals" in out[0]


@pytest.mark.parametrize("study", ("l18", "l20"))
def test_a_malformed_filer_refuses_the_coverage_and_the_freeze(w5, small, capsys, monkeypatch, study):
    bad = {"facts": {"us-gaap": {"GrossProfit": "junk"}}}
    broken = lambda sym: bad if sym == "S03" else _companyfacts(sym)  # noqa: E731  (1 of 24 is 4%)
    _cover(w5, study)
    _no_books(monkeypatch)
    assert _run(w5, study, "--coverage-only", value_facts_fetch=broken) == bt.FREEZE_REFUSED_EXIT
    out = _json(capsys)
    assert out["coverage_refused"] is True and any("status error" in r for r in out["reasons"]), out["reasons"]
    assert _run(w5, study, "--freeze", value_facts_fetch=broken) == bt.FREEZE_REFUSED_EXIT
    assert any("status error" in r for r in _json(capsys)["reasons"]) and not _frozen(w5, study).exists()


def test_l18s_floor_needs_a_us_gaap_figure_it_reads(w5, small, capsys, monkeypatch):
    def dei_only(sym):
        full = _companyfacts(sym)
        return full if NAMES.index(sym) < 10 else {"facts": {"dei": full["facts"]["dei"]}}

    _cover(w5, "l18")
    _no_books(monkeypatch)
    for mode in ("--coverage-only", "--freeze"):
        assert _run(w5, "l18", mode, value_facts_fetch=dei_only) == bt.FREEZE_REFUSED_EXIT
        assert any("below the 50% sanity floor" in r for r in _json(capsys)["reasons"])
    assert _run(w5, "l20", "--coverage-only", value_facts_fetch=dei_only) == 0  # L20 reads the share counts


def test_l19s_floor_counts_members_with_a_session_of_volume():
    cal = pd.bdate_range("2005-01-03", periods=5)
    volume = pd.DataFrame({n: (1.0 if i < 2 else 0.0) for i, n in enumerate(NAMES[:6])}, index=cal)
    u = {"calendar": cal, "members": NAMES[:6], "universe": {cal[-1]: NAMES[:6]}}
    out = bt.wave3_input_problems({"raw_volume": volume}, u, "2005-01-01", study="l19")
    assert len(out) == 1 and "a session with volume" in out[0] and "33.3%" in out[0]
    volume.iloc[0, 2] = 1.0
    assert bt.wave3_input_problems({"raw_volume": volume}, u, "2005-01-01", study="l19") == []


@pytest.mark.parametrize("study", STUDIES)
def test_no_frozen_coverage_refuses_the_freeze_before_any_data(w5, small, capsys, study):
    assert _run(w5, study, "--freeze", fetch=wx.raiser("bars were loaded")) == bt.FREEZE_REFUSED_EXIT
    assert any("no frozen coverage" in r for r in _json(capsys)["reasons"]) and not _frozen(w5, study).exists()


@pytest.mark.parametrize("study", STUDIES)
def test_a_changed_data_end_or_window_start_refuses_the_freeze(w5, small, measured, capsys, monkeypatch, study):
    _cover(w5, study)
    _no_books(monkeypatch)
    assert _run(w5, study, "--freeze", end="2009-11-30",
                fetch=Bars(start=START, periods=PERIODS - 14)) == bt.FREEZE_REFUSED_EXIT
    assert any("its frozen coverage to " + END in r for r in _json(capsys)["reasons"])
    monkeypatch.setitem(bt.WAVE5_RECIPES, study, replace(bt.WAVE5_RECIPES[study], floor_year=2009))
    assert _run(w5, study, "--freeze") == bt.FREEZE_REFUSED_EXIT
    assert any("window starts 2009-01-01" in r for r in _json(capsys)["reasons"])
    assert not _frozen(w5, study).exists()


@pytest.mark.parametrize("study", ("l18", "l20"))
def test_a_released_symbol_counts_as_having_no_facts(w5, small, measured, capsys, study):
    cache = str(w5["tmp"] / "facts.pkl")
    extra = ("--facts-cache", cache, "--released-failed-symbols", "S03")
    facts = Facts(fail={"S03"})
    rep = _cover(w5, study, *extra, value_facts_fetch=facts)
    assert rep["released_failed_symbols"] == ["S03"] and "S03" not in facts.calls
    last = rep["wave3_coverage"]["by_signal"][-1]
    assert last["status_no_facts"] == 1 and last["ranked"] == 23
    assert "S03" not in pd.read_pickle(cache)["items"]
    assert _run(w5, study, "--freeze", "--facts-cache", cache) == bt.FREEZE_REFUSED_EXIT  # release differs
    assert any("frozen coverage S03" in r for r in _json(capsys)["reasons"])
    assert _run(w5, study, "--freeze", *extra, value_facts_fetch=facts) == 0
    assert json.loads(_frozen(w5, study).read_text())["released_failed_symbols"] == ["S03"]


@pytest.mark.parametrize("study", ("l18", "l20"))
def test_releasing_a_symbol_that_did_not_fail_or_is_no_member_is_refused(w5, small, capsys, study):
    cache = str(w5["tmp"] / "facts.pkl")
    _cover(w5, study, "--facts-cache", cache)
    assert _run(w5, study, "--coverage-only", "--facts-cache", cache,
                "--released-failed-symbols", "S03") == bt.FREEZE_REFUSED_EXIT
    assert any("did not fail" in r for r in _json(capsys)["reasons"])
    assert _run(w5, study, "--coverage-only", "--released-failed-symbols", "ZZZ") == bt.FREEZE_REFUSED_EXIT
    assert any("not a universe member" in r for r in _json(capsys)["reasons"])


def test_l19_takes_no_release(w5, capsys):
    assert _run(w5, "l19", "--coverage-only", "--released-failed-symbols", "S03") == 1
    assert "--released-failed-symbols" in capsys.readouterr().err
    assert bt.RELEASABLE_STUDIES == ("l15", "l16", "l18", "l20")


# ---------------------------------------------------------------------------
# The facts, their cache and the sector map
# ---------------------------------------------------------------------------

def test_empty_answers_are_cached_failures_are_not_and_l20_copies_l18s_cache(w5, small, capsys):
    mine, theirs = w5["tmp"] / "l18.pkl", w5["tmp"] / "l20.pkl"
    first = Facts(fail={"S03"}, empty={"S04"})
    assert _run(w5, "l18", "--coverage-only", "--facts-cache", str(mine), value_facts_fetch=first) != 0
    payload = pd.read_pickle(mine)
    assert payload["kind"] == bt.WAVE5_FACTS_KIND and payload["items"]["S04"] == {}
    assert set(payload["items"]) == set(NAMES) - {"S03"}
    before = mine.read_bytes()
    second = Facts()
    assert _run(w5, "l20", "--coverage-only", "--facts-cache", str(theirs), "--facts-peer-cache", str(mine),
                value_facts_fetch=second) == 0
    assert second.calls == ["S03"] and sorted(first.calls) == NAMES
    assert mine.read_bytes() == before  # read only
    own = pd.read_pickle(theirs)["items"]
    assert set(own) == set(NAMES) and own["S04"] == {}
    third = Facts()
    assert _run(w5, "l18", "--coverage-only", "--facts-cache", str(mine), value_facts_fetch=third) == 0
    assert third.calls == ["S03"]  # the failure was not cached


def test_a_peer_cache_of_another_end_is_ignored(w5, small, capsys):
    peer = w5["tmp"] / "l18.pkl"
    pd.to_pickle({"kind": bt.WAVE5_FACTS_KIND, "as_of": "2009-11-30", "items": {n: {} for n in NAMES}}, peer)
    facts = Facts()
    assert _run(w5, "l20", "--coverage-only", "--facts-peer-cache", str(peer), value_facts_fetch=facts) == 0
    assert sorted(facts.calls) == NAMES


@pytest.mark.parametrize("study", ("l18", "l19", "l13"))
def test_the_peer_cache_flag_is_l20s_alone(w5, capsys, study):
    assert _run(w5, study, "--coverage-only", "--facts-peer-cache", str(w5["tmp"] / "x.pkl")) == 1
    assert "--facts-peer-cache is for --study l20" in capsys.readouterr().err


def test_l20_fetching_a_released_name_does_not_undo_l18s_release(w5, small, measured, capsys):
    """The reviewed deadlock: with one shared cache, L20's later success for a name L18 had
    released made L18's release "did not fail" for good, against its frozen coverage."""
    mine, theirs = str(w5["tmp"] / "l18.pkl"), str(w5["tmp"] / "l20.pkl")
    extra = ("--facts-cache", mine, "--released-failed-symbols", "S03")
    _cover(w5, "l18", *extra, value_facts_fetch=Facts(fail={"S03"}))
    later = Facts()
    _cover(w5, "l20", "--facts-cache", theirs, "--facts-peer-cache", mine, value_facts_fetch=later)
    assert later.calls == ["S03"] and "S03" in pd.read_pickle(theirs)["items"]
    assert _run(w5, "l18", "--freeze", *extra, value_facts_fetch=Facts(fail={"S03"})) == 0
    assert _frozen(w5, "l18").exists()


def test_trim_wave5_facts_keeps_only_what_l18_and_l20_read():
    full = _companyfacts("S00")
    full["facts"]["us-gaap"]["ResearchAndDevelopmentExpense"] = {"units": {"USD": []}}
    full["facts"]["srt"] = {"Junk": {}}
    out = bt.trim_wave5_facts(full)
    assert set(out["facts"]) == {"us-gaap", "dei"} and "ResearchAndDevelopmentExpense" not in out["facts"]["us-gaap"]
    assert set(out["facts"]["us-gaap"]) == set(_companyfacts("S00")["facts"]["us-gaap"])
    for empty in ({}, None, {"facts": {}}, {"facts": {"us-gaap": {"ResearchAndDevelopmentExpense": {}}}}):
        assert bt.trim_wave5_facts(empty) == {}


def test_the_wave5_fetch_uses_the_edgar_client_and_its_own_trim(monkeypatch):
    from data import edgar_fundamentals as ef

    full = _companyfacts("S00")
    full["facts"]["us-gaap"]["ResearchAndDevelopmentExpense"] = {"units": {"USD": []}}
    monkeypatch.setattr(ef, "get_cik", lambda s: "0000000001")
    monkeypatch.setattr(ef, "_http_get", lambda url: json.dumps(full).encode())
    assert bt.edgar_fetch_wave5_facts("S00") == bt.trim_wave5_facts(full)
    monkeypatch.setattr(ef, "_http_get", wx.raiser("429"))
    assert bt.edgar_fetch_wave5_facts("S00") is None


@pytest.mark.parametrize("study", ("l18", "l20"))
def test_the_sector_map_is_l2s_and_its_record_hashes_the_supplement(w5, small, capsys, monkeypatch, study):
    called = []
    monkeypatch.setattr(bt, "l2_sector_map", lambda: called.append(1) or dict(SECTORS))
    monkeypatch.setattr(bt, "default_sector_map", wx.raiser("the shared map alone"))
    _run(w5, study, "--coverage-only", sector_of=None)
    rec = _json(capsys)["sector_map"]
    assert called == [1] and rec["n_symbols"] == 30
    assert rec["sha256"] == hashlib.sha256(bt.SECTOR_CSV.read_bytes()).hexdigest()
    supplement = bt.L2_SECTOR_SUPPLEMENT_CSV
    assert rec["supplement"] == {"source": supplement.name,
                                 "sha256": hashlib.sha256(supplement.read_bytes()).hexdigest()}


# ---------------------------------------------------------------------------
# Lookahead through the runner
# ---------------------------------------------------------------------------

def _panel():
    frames = Bars(start=START, periods=PERIODS)(NAMES + ["SPY"], None, None, None)
    close = pd.DataFrame({k: f["Close"] for k, f in frames.items()})
    volume = pd.DataFrame({k: f["Volume"] for k, f in frames.items()})
    return close, close.copy(), volume, {n: _companyfacts(n) for n in NAMES}


def _perturb(panel, cut):
    """Every bar and volume after ``cut`` changed, every fact filed after it changed, and every
    fact public by then restated the next day."""
    adj, raw, volume, facts = panel
    rng = np.random.default_rng(99)
    late = adj.index > cut
    adj, raw, volume = adj.copy(), raw.copy(), volume.copy()
    noise = np.exp(rng.normal(0, 0.2, adj.loc[late].shape))
    adj.loc[late] = adj.loc[late].to_numpy() * noise
    raw.loc[late] = raw.loc[late].to_numpy() * noise * 0.25  # one 4-for-1 split the day after the cut
    volume.loc[late] = volume.loc[late].to_numpy() * rng.uniform(0.02, 50, volume.loc[late].shape)
    day, later = str(cut.date()), str((cut + pd.Timedelta(days=1)).date())
    out = {}
    for sym in facts:
        f = _companyfacts(sym)
        for ns, body in f["facts"].items():
            # Share counts move little: a wild count is an outlier and would change which years are usable.
            lo, hi = (0.8, 1.25) if ns == "dei" else (0.2, 5)
            for concept in body.values():
                for points in concept["units"].values():
                    public = [p for p in points if p["filed"] <= day]
                    for p in points:
                        if p["filed"] > day:
                            p["val"] *= float(rng.uniform(lo, hi))
                    points += [{**p, "val": p["val"] * float(rng.uniform(lo, hi)), "filed": later, "accn": "late"}
                               for p in public]
        out[sym] = f
    return adj, raw, volume, out


def _built(study, panel, monkeypatch):
    """What the runner hands to the shared read (its books and schedules)."""
    adj, raw, volume, facts = panel
    data = {"adj_close": adj, "raw_close": raw, "raw_volume": volume}
    got = {}

    def capture(report, data, u, built, *a, **k):
        got.update(built, window=report["stop"]["window_start"])
        return report

    with monkeypatch.context() as m:
        m.setattr(bt, "_wave3_read", capture)
        u = bt.price_universe(data, ["SPY"], None)
        bt.run_wave5(study, data, u, bt.Wave5Inputs(facts=facts, sector_of=SECTORS), TieredCostModel())
    return got


def _targets(built, arm, cut):
    return {str(d): dict(v) for d, v in built["schedules"][arm].items() if pd.Timestamp(d) <= cut}


CUT = pd.Timestamp("2008-08-29")


def _unwindowed(study, panel):
    """The runner's scoring and ranking before any window: every arm's targets, and books from
    one fixed first day. The window is left out on purpose: it is set from the whole history's
    coverage (the usable run ends at the last year), so later data may move it."""
    adj, raw, volume, facts = panel
    data = {"adj_close": adj, "raw_close": raw, "raw_volume": volume}
    u = bt.price_universe(data, ["SPY"], None)
    inputs = bt.Wave5Inputs(facts=facts, sector_of=SECTORS)
    bt.run_wave5(study, data, u, inputs, TieredCostModel(), coverage_only=True)
    cal = u["calendar"]
    built = bt.lab_recipe.build_recipe_books(bt.WAVE5_RECIPES[study], adj.reindex(cal), u["universe"],
                                             inputs.built["schedules"], TieredCostModel(), START,
                                             trade_prices=raw.reindex(cal))
    return inputs.built["schedules"], built["books"]


def _both(study):
    """On the panel and on the panel perturbed after ``CUT``."""
    panel = _panel()
    return _unwindowed(study, panel), _unwindowed(study, _perturb(panel, CUT))


def _past(schedules):
    return {arm: {str(d): dict(w) for d, w in plan.items() if pd.Timestamp(d) <= CUT}
            for arm, plan in schedules.items()}


@pytest.mark.parametrize("study", STUDIES)
def test_changing_everything_after_a_date_leaves_the_past_bit_identical(small, study):
    (a, books_a), (b, books_b) = _both(study)
    assert _past(a) == _past(b)
    assert all(any(_past(a)[arm].values()) for arm in a)
    future = False
    for arm in a:
        ra, rb = books_a[arm].returns, books_b[arm].returns
        assert len(ra[:CUT]) > 100
        pd.testing.assert_series_equal(ra[:CUT], rb[:CUT], check_exact=True)
        future = future or not np.allclose(ra[CUT:].iloc[1:60].to_numpy(), rb[CUT:].iloc[1:60].to_numpy())
    assert future  # the perturbation reached the books


@pytest.mark.parametrize("study", STUDIES)
def test_the_perturbation_check_catches_a_scorer_that_looks_ahead(small, monkeypatch, study):
    def leaky(*args):
        scorer = REAL_SCORER(*args)
        return lambda members, day, groups: scorer(
            members, min(day + pd.Timedelta(days=200), pd.Timestamp(END)), groups)

    monkeypatch.setattr(bt, "_wave5_scorer", leaky)
    (a, _), (b, _) = _both(study)
    assert _past(a) != _past(b)


@pytest.mark.parametrize("study", STUDIES)
def test_no_arm_of_the_recipe_fills_before_the_window(small, monkeypatch, study):
    built = _built(study, _panel(), monkeypatch)
    for arm, plan in built["schedules"].items():
        assert min(pd.Timestamp(d) for d in plan) >= pd.Timestamp(built["window"]), arm


# ---------------------------------------------------------------------------
# The scheduler
# ---------------------------------------------------------------------------

def _scheduler(w5, runner, pushes, when=datetime(2009, 12, 19, 3, 0, tzinfo=timezone.utc)):
    return ls.Scheduler(output_dir=w5["out"], cache_dir=w5["tmp"] / "cache", now_utc=when, runner=runner,
                        db=w5["db"], exclude_file=w5["exclude"], candidates_reader=lambda: NAMES + ["SPY", "QQQ"],
                        notifier=lambda t, m, p: pushes.append((t, m)), sleeve_stage=lambda s: [])


def test_the_scheduler_runs_wave_5_last_on_the_from2005_bars_and_l20_copies_l18s_facts():
    assert ls.GROUP_ORDER[-3:] == STUDIES
    assert {ls.BARS_FAMILY[s] for s in STUDIES} == {"from2005"}
    s = ls.Scheduler(output_dir=Path("/nonexistent/out"), cache_dir=Path("/c"), now_utc=None, runner=None,
                     notifier=None, candidates_reader=lambda: [])
    s.candidates_file = lambda: Path("/c/cands.txt")
    s.exclusions_file = lambda: Path("/c/ex.txt")
    end = date(2026, 12, 18)
    argv = {st: s.argv(st, end) for st in (*STUDIES, "l17")}
    assert len({_flag(a, "--bars-cache") for a in argv.values()}) == 1
    assert "from2005" in _flag(argv["l19"], "--bars-cache")
    assert _flag(argv["l18"], "--facts-cache") == "/c/l18_facts_2026-12-18.pkl"
    assert _flag(argv["l20"], "--facts-cache") == "/c/l20_facts_2026-12-18.pkl"
    assert _flag(argv["l20"], "--facts-peer-cache") == "/c/l18_facts_2026-12-18.pkl"
    assert "--facts-peer-cache" not in argv["l18"]
    assert not [a for a in argv["l19"] if a.startswith(("--facts", "--events"))]
    assert ls.dated_stems("l18") == ["l18_facts"] and ls.dated_stems("l20") == ["l20_facts"]
    for st in ("l18", "l20"):
        assert bt.L2_SECTOR_SUPPLEMENT_CSV.name in s.read_inputs(st, end)
    assert bt.L2_SECTOR_SUPPLEMENT_CSV.name not in s.read_inputs("l19", end)
    assert ls.FAILED_RELEASE_STUDIES == bt.RELEASABLE_STUDIES


def test_end_to_end_a_stopped_group_is_logged_and_the_family_is_final_after_all_three(w5, small, measured,
                                                                                     monkeypatch):
    """The real runner for wave 5 (a fake one for the rest): L18 keeps its registered thresholds and stops."""
    monkeypatch.setitem(bt.WAVE5_RECIPES, "l18", REGISTERED["l18"])
    fake, calls, pushes, facts = FakeRunner(w5["out"]), [], [], Facts()

    def runner(argv):
        argv = list(argv)
        study = _flag(argv, "--study")
        if study not in STUDIES:
            return fake(argv)
        calls.append((study, "freeze" if "--freeze" in argv else "coverage"))
        return bt.main(argv, fetch=w5["fetch"], harness_cls=FakeHarness, value_facts_fetch=facts, sector_of=SECTORS)

    events = _scheduler(w5, runner, pushes).run_pass()
    assert calls == [("l18", "coverage"), ("l19", "coverage"), ("l19", "freeze"), ("l20", "coverage"),
                     ("l20", "freeze")]
    assert sorted(facts.calls) == NAMES  # one fetch a name across L18, L20 and L20's read
    assert not _frozen(w5, "l18").exists() and _frozen(w5, "l19").exists() and _frozen(w5, "l20").exists()
    assert [e.study for e in events if e.kind == "stopped"] == ["l18"]
    assert not [e for e in events if e.kind == "error"]
    log = (w5["out"] / "lab_studies" / ls.LOG_FILE).read_text().splitlines()
    triggers = [json.loads(x)["trigger"] for x in log]
    assert triggers.count("l18_cash_profitability stopped (coverage STOP rule)") == 1
    assert triggers.count("wave5 Holm family final") == 1
    g = lg.guard_report(w5["out"], family="wave5")
    assert g["m"] == 3 and g["n_read"] == 2 and g["holm_final"] is True and g["stopped"] == [WAVE5["l18"]]
    n = len(calls)
    later = _scheduler(w5, runner, pushes, datetime(2009, 12, 22, 3, 0, tzinfo=timezone.utc)).run_pass()
    assert calls[n:] == [] and not [e for e in later if e.kind in ("error", "stopped")]


def test_one_groups_failure_leaves_the_family_provisional(w5):
    fake = FakeRunner(w5["out"], fail={"l19"})
    events = _scheduler(w5, fake, []).run_pass()
    assert _frozen(w5, "l18").exists() and _frozen(w5, "l20").exists() and not _frozen(w5, "l19").exists()
    assert {e.study for e in events if e.kind == "error"} == {"l19"}
    log = (w5["out"] / "lab_studies" / ls.LOG_FILE).read_text()
    assert "wave5 Holm family final" not in log


# --- L19: the volume must be as traded ---------------------------------------

@pytest.mark.parametrize("check,needle", [
    ({"splits": 19, "median": 1.0}, "only 19 splits"),
    ({"splits": 20, "median": 0.49}, "split-adjusted already"),
    ({"splits": 20, "median": float("nan")}, "split-adjusted already"),
    ({"splits": 20, "median": 0.5}, None),
])
def test_l19_volume_problems(check, needle):
    out = bt.l19_volume_problems(check)
    assert (needle is None and out == []) or needle in out[0]


@pytest.mark.parametrize("flag", ["--coverage-only", "--freeze"])
def test_l19_is_refused_when_its_volume_looks_split_adjusted(w5, small, capsys, monkeypatch, flag):
    if flag == "--freeze":
        _cover(w5, "l19")
    monkeypatch.setattr(bt.lab_volume_trend, "volume_unit_check", lambda *a, **k: {"splits": 300, "median": 0.02})
    assert _run(w5, "l19", flag) == bt.FREEZE_REFUSED_EXIT
    assert "split-adjusted already" in capsys.readouterr().err
    assert not _frozen(w5, "l19").exists()
