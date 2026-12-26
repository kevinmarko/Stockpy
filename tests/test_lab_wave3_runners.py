"""Wave 3's runners, loaders and permanent STOP (L14 to L16, registered 2026-12-21).

``run_l14`` / ``run_l15`` / ``run_l16`` in ``scripts/lab_backtest.py``, L15's and L16's FMP
loaders, and the scheduler and guards around a STOP in a frozen coverage pass. Everything here
is synthetic (random walks, made-up report and ex-dates): no network, no real bar, no real read.
The registered thresholds need 250 to 500 names, so ``small`` lowers them for 30 fake names.
"""
from __future__ import annotations

import contextlib
import io
import json
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from data import fmp_usage
from scripts import lab_backtest as bt
from scripts import lab_guards as lg
from scripts import lab_scheduler as ls
from tests import test_lab_wave2_exploratory as wx
from tests.test_lab_backtest import N_NAMES, FakeFetch, FakeHarness, _make_db
from tests.test_lab_scheduler import FakeRunner, _flag

WAVE3 = {"l14": "l14_residual_reversal", "l15": "l15_earnings_cycle", "l16": "l16_dividend_month"}
ARMS = {"l14": ("sector_losers", "raw_losers"), "l15": ("skip_late", "always_in"),
        "l16": ("predicted", "all_payers")}
STUDIES = tuple(WAVE3)
NAMES = [f"S{i:02d}" for i in range(N_NAMES)]
SECTORS = {n: f"sec{i % 3}" for i, n in enumerate(NAMES)}
END = "2007-10-31"
REAL_UNIVERSE = bt.price_universe
RETURN_WORDS = ("d_t", "sharpe", "return", "alpha", "beta", "drawdown", "gate", "p_better", "arms", "guard_inputs",
                "e_t", "exploratory")


class Rows:
    """A per-symbol vendor fetch. ``fail`` symbols return None; ``empty`` ones an empty list."""

    def __init__(self, make, fail=(), empty=()):
        self.make, self.fail, self.empty, self.calls, self.jobs = make, set(fail), set(empty), [], []

    def __call__(self, sym, job=None):
        self.calls.append(sym)
        self.jobs.append(job)
        return None if sym in self.fail else [] if sym in self.empty else self.make(sym)


def _reports(sym):
    i = NAMES.index(sym)
    days = [pd.Timestamp("2003-01-06") + pd.Timedelta(days=3 * i + 91 * k) for k in range(20)]
    return [{"symbol": sym, "event_date": str(d.date()), "eps_actual": 1.0, "eps_estimated": 0.9,
             "revenue_actual": 10.0, "revenue_estimated": 9.0, "last_updated": "2025-04-25", "source": "fmp"}
            for d in days]


def _dividends(sym):
    i = NAMES.index(sym)
    days = [pd.Timestamp("2002-01-09") + pd.DateOffset(months=i % 3 + 3 * k) for k in range(24)]
    return [{"symbol": sym, "date": str(d.date()), "dividend": 0.5, "adjDividend": 0.0, "frequency": "Quarterly"}
            for d in days]


@pytest.fixture()
def w3(tmp_path):
    symbols = NAMES + ["SPY", "QQQ"]
    fetch = FakeFetch(start="2004-01-02", periods=1010)
    exclude = tmp_path / "exclude.txt"
    exclude.write_text("SPY\nQQQ\n", encoding="utf-8")
    FakeHarness.instances = []
    return {"tmp": tmp_path, "db": _make_db(tmp_path / "q.db", symbols, fetch.cal), "fetch": fetch,
            "exclude": exclude, "out": tmp_path / "out", "events": Rows(_reports), "dividends": Rows(_dividends)}


@pytest.fixture()
def small(monkeypatch):
    """Thresholds a 30-name, 4-year panel can meet, and a 20-name universe."""
    l14, l15, l16 = (bt.lab_sector_reversal.L14Params, bt.lab_earnings_cycle.L15Params,
                     bt.lab_dividend_month.L16Params)
    monkeypatch.setattr(bt.lab_sector_reversal, "L14Params",
                        lambda: l14(min_names=5, stop_min_names=10, stop_min_years=2))
    monkeypatch.setattr(bt.lab_earnings_cycle, "L15Params", lambda: l15(floor_names=3, min_years=1.0))
    monkeypatch.setattr(bt.lab_dividend_month, "L16Params",
                        lambda: l16(thin_names=2, min_pool=10, min_predicted=3, min_years=1.0))
    real = bt.price_universe
    monkeypatch.setattr(bt, "price_universe",
                        lambda data, ex, sha: real(data, ex, sha, rule=bt.UniverseRule(size=20)))


@pytest.fixture()
def few_draws(monkeypatch):
    """Three registered strategies stand in for the 200 (speed)."""
    few, real = bt.lab_lottery.draw_wave2_strategies()[:3], bt.wave2_lottery_books
    monkeypatch.setattr(bt, "wave2_lottery_books", lambda *a, **k: real(*a, **{**k, "strategies": few}))


@pytest.fixture()
def measured(monkeypatch, few_draws):
    """With three draws the guard is unavailable; this stands in for a measured block."""
    monkeypatch.setattr(bt, "wave2_lottery_block", lambda *a, **k: {
        "status": "measured", "measurable": True, "passes": False, "metric": "alpha_vs_equal_weight",
        "e_t_mean_annualized": 0.0, "lottery_p90": 0.01, "n_measured": 200, "table": {"table_registered": True}})


def _run(w3, study, *extra, **kw):
    argv = ["--study", study, "--end", END, "--db", str(w3["db"]), "--exclude-file", str(w3["exclude"]),
            "--output-dir", str(w3["out"]), "--json", *extra]
    if "--freeze" not in extra:
        argv += ["--n-draws", "200"]  # a frozen read keeps the registered number of draws
    kw.setdefault("events_fetch", w3["events"])
    kw.setdefault("dividends_fetch", w3["dividends"])
    kw.setdefault("sector_of", SECTORS)
    kw.setdefault("fetch", w3["fetch"])
    return bt.main(argv, harness_cls=FakeHarness, **kw)


def _cover(w3, study, **kw):
    """Freeze ``study``'s coverage pass, as the scheduler does before any read. Returns its report."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert _run(w3, study, "--coverage-only", **kw) in (0, 2)
    rep = json.loads(buf.getvalue())
    path = lg.coverage_path(w3["out"], WAVE3[study])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"study": WAVE3[study], "frozen_at": "2007-11-01T03:00:00+00:00", "end": END,
                                "short_rebalances": rep["universe"]["short_rebalances"], "report": rep}))
    return rep


def _json(capsys):
    return json.loads(capsys.readouterr().out)


def _frozen(w3, study):
    return lg.frozen_path(w3["out"], WAVE3[study])


def _no_books(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a book was simulated")

    for mod in (bt.lab_books, bt.lab_price_books, bt.lab_sector_reversal, bt.lab_earnings_cycle,
                bt.lab_dividend_month, bt.lab_lottery):
        if hasattr(mod, "simulate_book"):
            monkeypatch.setattr(mod, "simulate_book", boom)


def _keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from _keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _keys(v)


# ---------------------------------------------------------------------------
# Coverage
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("study", STUDIES)
def test_coverage_counts_only_simulates_nothing_and_holds_no_return(w3, small, capsys, monkeypatch, study):
    _no_books(monkeypatch)
    code = _run(w3, study, "--coverage-only")
    rep = _json(capsys)
    assert code == 0 and rep["coverage_only"] is True and rep["study"] == WAVE3[study] and rep["wave"] == 3
    assert FakeHarness.instances == []
    assert set(rep["stop"]) >= {"triggered", "reasons", "window_start"}
    assert rep["stop"]["triggered"] is False and rep["stop"]["reasons"] == []
    assert rep["stop"]["window_start"] >= "2005-01-01"
    assert rep["universe"]["short_rebalances"] == 0
    keys = set(_keys(rep)) - {"symbols_with_return_bars"}  # a count of names in the shared data block
    bad = [k for k in keys if any(w == k.lower() or (len(w) > 4 and w in k.lower()) for w in RETURN_WORDS)]
    assert bad == []
    assert ("sector_map" in rep) == (study == "l14")


@pytest.mark.parametrize("study", STUDIES)
def test_coverage_text_names_the_window_and_the_stop_rule(w3, small, capsys, study):
    argv = ["--study", study, "--end", END, "--db", str(w3["db"]), "--exclude-file", str(w3["exclude"]),
            "--output-dir", str(w3["out"]), "--coverage-only"]
    assert bt.main(argv, fetch=w3["fetch"], events_fetch=w3["events"], dividends_fetch=w3["dividends"],
                   sector_of=SECTORS) == 0
    out = capsys.readouterr().out
    assert "no return computed" in out and "Registered window starts: 2005" in out
    assert "STOP rule: not triggered" in out and "Sharpe" not in out


def test_coverage_carries_each_files_listed_counts(w3, small, capsys):
    covs = {}
    for study in STUDIES:
        _run(w3, study, "--coverage-only")
        covs[study] = _json(capsys)["wave3_coverage"]
    assert {"years", "name_turnover", "mean_largest_sector_share"} <= set(covs["l14"])
    assert {"left_out", "weeks_at_floor", "by_year"} <= set(covs["l15"])
    assert {"followup", "payer_type_member_months", "name_turnover", "thin_months"} <= set(covs["l16"])


@pytest.mark.parametrize("study,kw,needle", [
    ("l14", {"sector_of": {}}, "sector map is empty"),
    ("l15", {"events_fetch": Rows(_reports, fail={"S03"})}, " fetches failed"),
    ("l15", {"events_fetch": Rows(_reports, empty=NAMES)}, "no name has a single vendor row"),
    ("l16", {"dividends_fetch": Rows(_dividends, fail={"S03"})}, " fetches failed"),
    ("l16", {"dividends_fetch": Rows(_dividends, empty=NAMES)}, "no name has a single vendor row"),
    ("l16", {"fetch": FakeFetch(start="2006-01-02", periods=480)}, "not at the data start 2004-01-01"),
])
def test_coverage_is_refused_on_broken_inputs_so_no_stop_is_frozen_from_them(w3, small, capsys, study, kw, needle):
    # A frozen STOP is permanent; a vendor gap must not become one.
    assert _run(w3, study, "--coverage-only", **kw) == bt.FREEZE_REFUSED_EXIT
    out = _json(capsys)
    assert out["coverage_refused"] is True and any(needle in r for r in out["reasons"])


# ---------------------------------------------------------------------------
# The read
# ---------------------------------------------------------------------------

LISTED = {
    "l14": {"beta_alpha_sector_losers_on_raw_losers", "beta_alpha_sector_losers_on_equal_weight",
            "mean_largest_sector_share", "overlap_sector_losers_in_raw_losers"},
    "l15": {"beta_alpha_skip_late_on_always_in", "left_out_vs_always_in"},
    "l16": {"beta_alpha_predicted_on_all_payers", "predicted_vs_not_predicted",
            "predictions_followed_by_an_ex_date"},
}


@pytest.mark.parametrize("study", STUDIES)
def test_the_read_has_the_raw_primary_every_listed_item_both_gates_and_the_lottery(w3, small, few_draws, capsys,
                                                                                  study):
    assert _run(w3, study) in (0, 2)
    rep = _json(capsys)
    trt, ctl = ARMS[study]
    assert rep["wave"] == 3 and rep["labels"] == {"treatment": trt, "control": ctl}
    assert rep["primary_read"]["metric"] == "raw_d_t" and np.isfinite(rep["primary_read"]["d_t"]["p_better"])
    assert rep["comparison_start"] >= rep["stop"]["window_start"] and rep["stop"]["triggered"] is False
    assert set(rep["gate"]) == {trt, ctl}
    ex = rep["exploratory"]
    assert LISTED[study] | {"gross_d_t", "turnover"} | {f"{a}_vs_{r}" for a in (trt, ctl)
                                                        for r in ("equal_weight", "control")} <= set(ex)
    assert [k for k, v in ex.items() if isinstance(v, dict) and v.get("status") == "unavailable"] == []
    assert set(ex["turnover"]) == {trt, ctl}
    assert all(v["mean_value_traded_per_fill"] > 0 for v in ex["turnover"].values())
    assert rep["guard_inputs"]["wave2_lottery"]["metric"] == "alpha_vs_equal_weight"
    assert "lottery_null_diagnostics" in rep[bt.EXPLORATORY_REVIEW_KEY]
    # A 2004 to 2007 panel has no 2015+ days: the sub-period says so and the read stands.
    assert "d_t" in rep["subperiod_2015"] or rep["subperiod_2015"]["status"] == "unavailable"
    if study in ("l15", "l16"):
        side = ex["left_out_vs_always_in" if study == "l15" else "predicted_vs_not_predicted"]
        assert {"net", "gross", "start", "fills_without_a_name"} <= set(side)


@pytest.mark.parametrize("study", STUDIES)
def test_the_read_prints_as_text(w3, small, few_draws, capsys, study):
    argv = ["--study", study, "--end", END, "--db", str(w3["db"]), "--exclude-file", str(w3["exclude"]),
            "--output-dir", str(w3["out"]), "--n-draws", "200"]
    assert bt.main(argv, fetch=w3["fetch"], harness_cls=FakeHarness, events_fetch=w3["events"],
                   dividends_fetch=w3["dividends"], sector_of=SECTORS) in (0, 2)
    assert f"d_t ({ARMS[study][0]} - {ARMS[study][1]})" in capsys.readouterr().out


@pytest.mark.parametrize("study", STUDIES)
def test_a_failing_exploratory_item_changes_nothing_else(w3, small, few_draws, capsys, monkeypatch, study):
    _run(w3, study)
    normal = _json(capsys)
    monkeypatch.setattr(bt, "_arm_turnover", wx.raiser("turnover"))
    monkeypatch.setattr(bt, "wave2_lottery_diagnostics", wx.raiser("diag"))
    _run(w3, study)
    broken = _json(capsys)
    assert broken["exploratory"].pop("turnover") == {a: wx.unavailable("turnover") for a in ARMS[study]}
    assert broken[bt.EXPLORATORY_REVIEW_KEY]["lottery_null_diagnostics"] == wx.unavailable("diag")
    normal["exploratory"].pop("turnover")
    wx.assert_only_the_block_differs(normal, broken)


@pytest.mark.parametrize("study", STUDIES)
def test_the_exploratory_review_block_decides_nothing(w3, small, few_draws, capsys, study):
    _run(w3, study)
    wx.assert_block_is_inert(study, _json(capsys), w3["tmp"])


@pytest.mark.parametrize("study", STUDIES)
def test_a_stopped_read_simulates_nothing_and_is_never_frozen(w3, capsys, monkeypatch, study):
    # The registered thresholds: 30 names over four years stop every group.
    _no_books(monkeypatch)
    _run(w3, study)
    rep = _json(capsys)
    assert rep["stop"]["triggered"] is True and rep["stop"]["reasons"]
    assert rep["comparison_start"] is None and rep["primary_read"]["d_t"].get("p_better") is None
    assert "STOP rule" in rep["primary_read"]["d_t"]["reason"]
    assert "gate" not in rep and "guard_inputs" not in rep and "arms" not in rep
    assert _run(w3, study, "--freeze") == bt.FREEZE_REFUSED_EXIT
    assert not _frozen(w3, study).exists()


# ---------------------------------------------------------------------------
# Lookahead through the runner
# ---------------------------------------------------------------------------

def _panel():
    frames = FakeFetch(start="2004-01-02", periods=1010)(NAMES + ["SPY"], None, None, None)
    close = pd.DataFrame({k: f["Close"] for k, f in frames.items()})
    vol = pd.DataFrame({k: f["Volume"] for k, f in frames.items()})
    return close, vol, {n: _reports(n) for n in NAMES}, {n: _dividends(n) for n in NAMES}


def _perturb(panel, cut):
    """Every bar, volume, report and ex-date after ``cut`` changed."""
    close, vol, reports, divs = panel
    rng = np.random.default_rng(99)
    late = close.index > cut
    close, vol = close.copy(), vol.copy()
    close.loc[late] = close.loc[late].to_numpy() * np.exp(rng.normal(0, 0.2, close.loc[late].shape))
    vol.loc[late] = vol.loc[late].to_numpy() * rng.uniform(0.2, 5, vol.loc[late].shape)

    def move(rows, key):
        out = {}
        for s, rs in rows.items():
            out[s] = [r if pd.Timestamp(r[key]) <= cut else
                      {**r, key: str((pd.Timestamp(r[key]) + pd.Timedelta(days=int(rng.integers(5, 40)))).date()),
                       **({"eps_actual": 7.0} if key == "event_date" else {"dividend": 3.0})} for r in rs]
        return out

    return close, vol, move(reports, "event_date"), move(divs, "date")


def _built(study, panel, monkeypatch):
    """What the runner hands to the shared read (its books and schedules)."""
    close, vol, reports, divs = panel
    data = {"adj_close": close, "raw_close": close, "raw_volume": vol}
    got = {}

    def capture(report, data, u, built, *a, **k):
        got.update(built, window=report["stop"]["window_start"])
        return report

    from execution.cost_model import TieredCostModel
    with monkeypatch.context() as m:
        m.setattr(bt, "_wave3_read", capture)
        u = bt.price_universe(data, ["SPY"], None)
        run = {"l14": bt.run_l14, "l15": bt.run_l15, "l16": bt.run_l16}[study]
        run(data, u, {"l14": SECTORS, "l15": reports, "l16": divs}[study], TieredCostModel())
    return got


def _targets(built, arm, cut):
    return {str(d): (list(v) if not isinstance(v, dict) else v) for d, v in built["schedules"][arm].items()
            if pd.Timestamp(d) <= cut}


@pytest.mark.parametrize("study", STUDIES)
def test_changing_everything_after_a_date_leaves_the_past_bit_identical(small, monkeypatch, study):
    panel, cut = _panel(), pd.Timestamp("2006-08-31")
    a, b = _built(study, panel, monkeypatch), _built(study, _perturb(panel, cut), monkeypatch)
    assert a["window"] == b["window"]
    future = False
    for arm in ARMS[study]:
        ta = _targets(a, arm, cut)
        assert ta and ta == _targets(b, arm, cut)
        ra, rb = a["books"][arm].returns, b["books"][arm].returns
        assert len(ra[:cut]) > 100
        pd.testing.assert_series_equal(ra[:cut], rb[:cut], check_exact=True)
        future = future or not np.allclose(ra[cut:].iloc[1:60].to_numpy(), rb[cut:].iloc[1:60].to_numpy())
    assert future  # the perturbation reached the books
    # Mutation check: the same change dated a month earlier is seen before ``cut``.
    c = _built(study, _perturb(panel, cut - pd.Timedelta(days=45)), monkeypatch)
    assert any(not np.array_equal(a["books"][x].returns[:cut].to_numpy(), c["books"][x].returns[:cut].to_numpy())
               for x in ARMS[study])


def test_no_arm_fills_before_the_registered_window(small, monkeypatch):
    for study in STUDIES:
        built = _built(study, _panel(), monkeypatch)
        for arm in ARMS[study]:
            assert min(pd.Timestamp(d) for d in built["schedules"][arm]) >= pd.Timestamp(built["window"])


# ---------------------------------------------------------------------------
# Freeze
# ---------------------------------------------------------------------------

def test_freeze_with_the_real_200_draws_round_trips_through_the_guards(w3, small, capsys):
    _cover(w3, "l14")
    assert _run(w3, "l14", "--freeze") == 0
    capsys.readouterr()
    rep = json.loads(_frozen(w3, "l14").read_text())
    lot = rep["guard_inputs"]["wave2_lottery"]
    assert lot["status"] == "measured" and lot["table"]["table_registered"] is True and lot["n_strategies"] == 200
    g = lg.guard_report(w3["out"], family="wave3")
    assert g["n_read"] == 1 and g["holm_final"] is False
    row = [r for r in g["groups"].values() if r["holm"]["read"]]
    assert len(row) == 1 and row[0]["holm"]["p"] == pytest.approx(rep["primary_read"]["d_t"]["p_better"])


@pytest.mark.parametrize("study", STUDIES)
def test_a_clean_read_freezes_once(w3, small, measured, capsys, study):
    _cover(w3, study)
    assert _run(w3, study, "--freeze") == 0
    before = _frozen(w3, study).read_bytes()
    capsys.readouterr()
    assert _run(w3, study, "--freeze") == 0  # prints the frozen read; nothing is recomputed
    assert _frozen(w3, study).read_bytes() == before


@pytest.mark.parametrize("study,kw", [
    ("l15", {"events_fetch": Rows(_reports, fail={"S03"})}),
    ("l16", {"dividends_fetch": Rows(_dividends, fail={"S03"})}),
])
def test_a_partial_fetch_refuses_the_freeze_before_any_book(w3, small, capsys, monkeypatch, study, kw):
    _no_books(monkeypatch)
    _cover(w3, study)
    assert _run(w3, study, "--freeze", **kw) == bt.FREEZE_REFUSED_EXIT
    assert _json(capsys)["freeze_refused"] is True and not _frozen(w3, study).exists()


def test_l14_with_an_empty_sector_map_is_not_frozen(w3, small, measured, capsys):
    _cover(w3, "l14")
    assert _run(w3, "l14", "--freeze", sector_of={}) == bt.FREEZE_REFUSED_EXIT
    assert any("sector map is empty" in r for r in _json(capsys)["reasons"])
    assert not _frozen(w3, "l14").exists()


@pytest.mark.parametrize("study", STUDIES)
def test_an_unavailable_lottery_an_errored_gate_or_a_short_universe_is_not_frozen(w3, small, capsys, monkeypatch,
                                                                                  few_draws, study):
    _cover(w3, study)
    assert _run(w3, study, "--freeze") == bt.FREEZE_REFUSED_EXIT  # three draws are not the registered 200
    assert any("lottery" in r for r in _json(capsys)["reasons"])
    monkeypatch.setattr(FakeHarness, "run", wx.raiser("disk full"))
    assert _run(w3, study, "--freeze") == bt.FREEZE_REFUSED_EXIT
    assert any("errored" in r for r in _json(capsys)["reasons"])
    monkeypatch.setattr(bt, "price_universe", REAL_UNIVERSE)  # 30 names against the registered 500
    assert _run(w3, study, "--freeze") == bt.FREEZE_REFUSED_EXIT
    assert any("short of 500" in r for r in _json(capsys)["reasons"])
    assert not _frozen(w3, study).exists()


@pytest.mark.parametrize("study", STUDIES)
def test_a_lottery_build_failure_raises_and_freezes_nothing(w3, small, monkeypatch, study):
    _cover(w3, study)
    monkeypatch.setattr(bt, "wave2_lottery_books", wx.raiser("lottery build failed"))
    assert _run(w3, study, "--freeze") == 1
    assert not _frozen(w3, study).exists()


# ---------------------------------------------------------------------------
# The loaders
# ---------------------------------------------------------------------------

class Job:
    """An FMP bulk job. ``refuse_after`` requests, the reservation is used up."""

    def __init__(self, admitted=True, refuse_after=None):
        self.metered, self.complete, self.admitted, self.left, self.closed = True, admitted, admitted, refuse_after, 0

    def describe(self):
        return "FMP job: test"

    def require_complete(self):
        if not self.admitted:
            raise fmp_usage.NotAdmitted(self)
        return self

    def request_refusal(self):
        if self.left is None:
            return None
        self.left -= 1
        return "used up" if self.left < 0 else None

    def close(self):
        self.closed += 1


@pytest.fixture()
def admits(monkeypatch):
    state = {"job": Job(), "calls": []}

    def admit(name, estimates, **kw):
        state["calls"].append((name, dict(estimates)))
        return state["job"]

    monkeypatch.setattr(fmp_usage, "admit", admit)
    return state


def test_l16_admits_once_for_the_whole_list_and_passes_the_job(admits, tmp_path):
    cache, fetch = tmp_path / "d.pkl", Rows(_dividends, fail={"S02"}, empty={"S01"})
    out = bt.load_l16_dividends(NAMES[:4], END, fetch=fetch, cache=cache)
    assert admits["calls"] == [("lab_backtest:l16_dividends",
                                {n: bt.L16_DIVIDENDS_ESTIMATE_BYTES for n in NAMES[:4]})]
    assert fetch.jobs == [admits["job"]] * 4 and admits["job"].closed == 1
    assert out["rows"]["S01"] == [] and out["rows"]["S02"] is None and len(out["rows"]["S00"]) == 24
    assert out["stats"] == {"requested": 4, "from_l16_cache": 0, "fetched": 4, "failed": 1}
    payload = pd.read_pickle(cache)
    assert payload["kind"] == "fmp_dividend_rows" and set(payload["items"]) == {"S00", "S01", "S03"}
    assert not Path(str(cache) + ".tmp").exists()
    # The next run for the same end asks only for the failure; another end starts over.
    again = Rows(_dividends)
    assert bt.load_l16_dividends(NAMES[:4], END, fetch=again, cache=cache)["stats"]["from_l16_cache"] == 3
    assert again.calls == ["S02"]
    fresh = Rows(_dividends)
    bt.load_l16_dividends(NAMES[:4], "2007-11-30", fetch=fresh, cache=cache)
    assert fresh.calls == NAMES[:4]


def test_l16_a_used_up_reservation_leaves_failures_not_empty_lists(admits):
    admits["job"] = Job(refuse_after=2)
    fetch = Rows(_dividends)
    out = bt.load_l16_dividends(NAMES[:4], END, fetch=fetch)
    assert fetch.calls == NAMES[:2] and out["rows"]["S03"] is None and out["stats"]["failed"] == 2


def test_l16_a_foreign_cache_is_an_error(tmp_path):
    pd.to_pickle({"kind": "fmp_earnings_rows", "items": {}, "as_of": END}, tmp_path / "x.pkl")
    with pytest.raises(RuntimeError, match="pass a separate cache file"):
        bt.load_l16_dividends(["S00"], END, fetch=Rows(_dividends), cache=tmp_path / "x.pkl")


def test_the_dividends_fetch_tells_a_failure_from_an_empty_list(monkeypatch):
    from data import fmp_client
    answers = {"A": [], "B": {"Error Message": "x"}, "C": [{"date": "2020-01-02"}], "D": ["x"]}

    def dividends(symbol, limit=None, *, job=None):
        if symbol == "E":
            raise fmp_client.FMPUnavailable("down")
        return answers[symbol]

    monkeypatch.setattr(fmp_client, "dividends", dividends)
    assert [bt.fmp_fetch_dividends(s) for s in "ABCDE"] == [[], None, [{"date": "2020-01-02"}], None, None]


@pytest.mark.parametrize("study,flag,key", [("l15", "--events-cache", "events"),
                                            ("l16", "--dividends-cache", "dividends")])
def test_a_refused_job_exits_75_with_nothing_fetched_or_written(w3, small, monkeypatch, study, flag, key):
    cache = w3["tmp"] / "rows.pkl"
    _cover(w3, study)
    w3[key].calls.clear()

    def admit(name, estimates, **kw):
        # The bars' own job is admitted; only the vendor rows' job is refused.
        return Job(admitted=not name.startswith(f"lab_backtest:{study}"))

    monkeypatch.setattr(fmp_usage, "admit", admit)
    for mode in ("--coverage-only", "--freeze"):
        assert _run(w3, study, mode, flag, str(cache)) == fmp_usage.EXIT_NOT_ADMITTED == 75
    assert w3[key].calls == [] and not cache.exists() and not _frozen(w3, study).exists()


def test_l15_reads_l13s_cache_for_the_same_end_only_and_writes_every_row_to_its_own(admits, tmp_path):
    peer, own = tmp_path / "l13.pkl", tmp_path / "l15.pkl"
    bt.load_l13_events(NAMES[:3], END, fetch=Rows(_reports), cache=peer)
    before = peer.read_bytes()
    fetch = Rows(_reports)
    out = bt.load_l13_events(NAMES[:4], END, fetch=fetch, cache=own, study="l15", peer_cache=peer)
    assert fetch.calls == ["S03"] and out["stats"]["from_peer_cache"] == 3
    assert admits["calls"][-1][0] == "lab_backtest:l15_events" and set(admits["calls"][-1][1]) == {"S03"}
    assert out["rows"]["S00"] == _reports("S00")
    assert peer.read_bytes() == before and set(pd.read_pickle(own)["items"]) == set(NAMES[:4])
    stale = Rows(_reports)
    bt.load_l13_events(NAMES[:3], "2007-11-30", fetch=stale, study="l15", peer_cache=peer)
    assert stale.calls == NAMES[:3]
    (tmp_path / "broken.pkl").write_bytes(b"not a pickle")
    broken = Rows(_reports)
    bt.load_l13_events(["S00"], END, fetch=broken, study="l15", peer_cache=tmp_path / "broken.pkl")
    assert broken.calls == ["S00"]


def test_l13s_own_loader_call_is_unchanged(admits):
    out = bt.load_l13_events(["S00"], END, fetch=Rows(_reports))
    assert admits["calls"][0][0] == "lab_backtest:l13_events"
    assert "from_l13_cache" in out["stats"] and "from_peer_cache" not in out["stats"]


def test_the_new_flags_are_refused_for_other_studies(w3, capsys):
    for study, flag in (("l13", "--events-peer-cache"), ("l15", "--dividends-cache"), ("l16", "--events-store")):
        assert _run(w3, study, "--coverage-only", flag, str(w3["tmp"] / "x")) == 1
        assert flag in capsys.readouterr().err


# ---------------------------------------------------------------------------
# The scheduler and the permanent STOP
# ---------------------------------------------------------------------------

def _scheduler(w3, runner, pushes, when=datetime(2007, 11, 1, 3, 0, tzinfo=timezone.utc), **kw):
    return ls.Scheduler(output_dir=w3["out"], cache_dir=w3["tmp"] / "cache", now_utc=when, runner=runner,
                        db=w3["db"], exclude_file=w3["exclude"], candidates_reader=lambda: NAMES + ["SPY", "QQQ"],
                        notifier=lambda t, m, p: pushes.append((t, m)), sleeve_stage=lambda s: [], **kw)


def _triggers(w3):
    return [json.loads(x)["trigger"] for x in (w3["out"] / "lab_studies" / ls.LOG_FILE).read_text().splitlines()]


def test_the_scheduler_gives_each_group_its_bars_and_its_own_caches():
    assert ls.GROUP_ORDER[-7:] == (*STUDIES, "l17", "l18", "l19", "l20")
    assert {ls.BARS_FAMILY[s] for s in STUDIES} == {"from2004"} == {ls.BARS_FAMILY["l7"]}
    s = ls.Scheduler(output_dir=Path("/nonexistent/out"), cache_dir=Path("/c"), now_utc=None, runner=None,
                     notifier=None, candidates_reader=lambda: [])
    s.candidates_file = lambda: Path("/c/cands.txt")
    s.exclusions_file = lambda: Path("/c/ex.txt")
    argv = {st: s.argv(st, date(2026, 12, 18)) for st in STUDIES}
    assert _flag(argv["l15"], "--events-cache") == "/c/l15_events_2026-12-18.pkl"
    assert _flag(argv["l15"], "--events-peer-cache") == "/c/l13_events_2026-12-18.pkl"
    assert _flag(argv["l15"], "--events-store") == "/c/l7_events_store.json"
    assert _flag(argv["l16"], "--dividends-cache") == "/c/l16_dividends_2026-12-18.pkl"
    assert not [a for a in argv["l14"] if a.startswith(("--events", "--dividends"))]


def test_end_to_end_two_groups_freeze_and_a_stopped_one_never_reads(w3, small, measured, capsys, monkeypatch):
    """The real runner for wave 3 (a fake one for the rest): L16 keeps its registered thresholds and stops."""
    from validation import lab_dividend_month as dm
    monkeypatch.setattr(dm, "L16Params", type(dm.build_l16_books.__kwdefaults__["params"]))
    fake, calls, pushes = FakeRunner(w3["out"]), [], []

    def runner(argv):
        argv = list(argv)
        study = _flag(argv, "--study")
        if study not in STUDIES:
            return fake(argv)
        calls.append((study, "freeze" if "--freeze" in argv else "coverage"))
        return bt.main(argv, fetch=w3["fetch"], harness_cls=FakeHarness, events_fetch=w3["events"],
                       dividends_fetch=w3["dividends"], sector_of=SECTORS)

    events = _scheduler(w3, runner, pushes).run_pass()
    assert calls == [("l14", "coverage"), ("l14", "freeze"), ("l15", "coverage"), ("l15", "freeze"),
                     ("l16", "coverage")]
    assert _frozen(w3, "l14").exists() and _frozen(w3, "l15").exists() and not _frozen(w3, "l16").exists()
    stopped = [e for e in events if e.kind == "stopped"]
    assert [e.study for e in stopped] == ["l16"] and "never runs" in stopped[0].detail
    assert not [e for e in events if e.kind == "error"]
    trig = _triggers(w3)
    assert trig.count("l16_dividend_month stopped (coverage STOP rule)") == 1
    assert trig.count("wave3 Holm family final") == 1 and "l16_dividend_month frozen" not in trig
    final = [e for e in events if e.kind == "guards" and "wave 3" in e.detail.lower() and "final" in e.detail][0]
    assert "2 of 3 reads frozen" in final.detail and "l16_dividend_month" in final.detail and "p = 1" in final.detail
    g = lg.guard_report(w3["out"], family="wave3")
    assert g["m"] == 3 and g["n_read"] == 2 and g["holm_final"] is True and g["stopped"] == ["l16_dividend_month"]
    assert "stopped by its coverage STOP rule" in "\n".join(lg.guard_lines(g))
    # Later nights: no read, no error, no second push or log line, even with a release on file.
    n_push, n_calls = len(pushes), len(calls)
    ls.release_short(w3["out"], "l16", datetime(2007, 11, 2, tzinfo=timezone.utc))
    later = _scheduler(w3, runner, pushes, datetime(2007, 11, 2, 3, 0, tzinfo=timezone.utc)).run_pass()
    assert calls[n_calls:] == [] and _triggers(w3) == trig
    assert not [e for e in later if e.kind in ("error", "stopped")]
    assert not [p for p in pushes[n_push:] if "l16" in str(p)]
    # A manual freeze is refused before any data is loaded.
    assert _run(w3, "l16", "--freeze", fetch=wx.raiser("bars were loaded")) == bt.FREEZE_REFUSED_EXIT
    assert "its frozen coverage triggered the STOP rule" in capsys.readouterr().err


def _coverage(out, name, stop):
    p = lg.coverage_path(out, name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"report": {"stop": stop}, "frozen_at": "t"}) if stop != "garbage" else "{",
                 encoding="utf-8")


@pytest.mark.parametrize("stop,expected", [
    ({"triggered": True, "reasons": ["7 years"]}, ["7 years"]), ({"triggered": True}, ["no reason recorded"]),
    ({"triggered": False, "reasons": []}, None), ({"triggered": "yes"}, None), ({"triggered": 1}, None),
    ({}, None), (None, None), ("garbage", None),
])
def test_only_a_real_true_in_a_readable_wave3_coverage_is_a_stop(tmp_path, stop, expected):
    _coverage(tmp_path, WAVE3["l15"], stop)
    got = lg.coverage_stop(tmp_path, WAVE3["l15"])
    assert (got and got["reasons"]) == expected
    _coverage(tmp_path, "l11_net_issuance", {"triggered": True, "reasons": ["x"]})
    assert lg.coverage_stop(tmp_path, "l11_net_issuance") is None  # waves 1 and 2 are unchanged
    assert lg.coverage_stop(tmp_path, WAVE3["l14"]) is None        # nothing frozen


def test_all_three_stopped_is_a_final_family_with_no_read(tmp_path):
    for name in WAVE3.values():
        _coverage(tmp_path, name, {"triggered": True, "reasons": ["x"]})
    g = lg.guard_report(tmp_path, family="wave3")
    assert g["m"] == 3 and g["n_read"] == 0 and g["holm_final"] is True and len(g["stopped"]) == 3
    assert "stopped" not in lg.guard_report(tmp_path, family="wave2")


def test_a_dry_run_records_no_stop(w3):
    _coverage(w3["out"], WAVE3["l16"], {"triggered": True, "reasons": ["x"]})
    s = _scheduler(w3, FakeRunner(w3["out"]), [], dry_run=True)
    before = sorted(p.name for p in (w3["out"] / "lab_studies").iterdir())
    assert s.stopped("l16") is True
    assert sorted(p.name for p in (w3["out"] / "lab_studies").iterdir()) == before


def test_one_groups_refusal_leaves_the_others_alone(w3):
    fake = FakeRunner(w3["out"], fail={"l15"})
    events = _scheduler(w3, fake, []).run_pass()
    assert _frozen(w3, "l14").exists() and _frozen(w3, "l16").exists() and not _frozen(w3, "l15").exists()
    assert {e.study for e in events if e.kind == "error"} == {"l15"}
    assert "wave3 Holm family final" not in _triggers(w3)
