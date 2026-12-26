"""Paper lab L17 (docs/experiments/l17_low_turnover_reversal.md): losers kept until they recover.

The sell rule on hand-built rankings, both arms' books, lookahead, the runner, its own guard family
(alpha 0.05 / 3), eligibility with another group's sleeve as control, and backtest-to-sleeve parity.
Synthetic data only: no network, no real bar, no real read.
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

from execution import lab_eligibility as le
from execution import lab_registry as lr
from execution import lab_sleeves
from execution.cost_model import TieredCostModel
from scripts import lab_backtest as bt
from scripts import lab_guards as lg
from scripts import lab_scheduler as ls
from scripts import lab_sleeve_build as sb
from tests.test_lab_eligibility import freeze, weekdays
from tests.test_lab_eligibility import _gate as lab_gate
from tests.test_lab_wave3_runners import FakeHarness, _run, few_draws, measured, w3  # noqa: F401  (fixtures)
from validation import lab_patient_reversal as pr
from validation import lab_price_books as pb

GROUP = "l17_low_turnover_reversal"
L5 = "l5_short_term_reversal"
SLEEVE = f"lab/{GROUP}/patient_losers"
CONTROL = f"lab/{L5}/losers"
P = pr.L17Params(min_names=2, frac=0.2)      # ten names: a book of 2, kept while in the worst 5
TEN = list("ABCDEFGHIJ")


# ---------------------------------------------------------------------------
# The sell rule
# ---------------------------------------------------------------------------

def test_the_registered_constants():
    p = pr.L17Params()
    assert (p.window, p.frac, p.min_names, p.keep_frac) == (5, 0.10, 50, 0.50)
    assert pr.ARMS == ("patient_losers", "losers")


@pytest.mark.parametrize("held, expect", [
    ([], ["A", "B"]),                    # the first book is L5's
    (["D", "E"], ["D", "E"]),            # ranks 4 and 5 of 10: the worse half, both kept
    (["E", "F"], ["A", "E"]),            # rank 6 is in the better half: sold, the biggest loser comes in
    (["A", "J"], ["A", "B"]),            # the vacancy skips the name already held
    (["Z", "C"], ["A", "C"]),            # a name that cannot be ranked is sold
    (["C", "D", "E"], ["C", "D"]),       # more kept than the book holds: the biggest losers stay
])
def test_a_held_name_stays_only_while_it_ranks_in_the_worse_half(held, expect):
    assert pr.patient_selection(TEN, held, P) == expect


def test_with_an_odd_count_the_middle_name_is_in_the_better_half():
    nine = TEN[:9]                       # half of 9 is 4.5: rank 4 stays, rank 5 goes
    assert "D" in pr.patient_selection(nine, ["D"], P)
    assert "E" not in pr.patient_selection(nine, ["E"], P)


def test_nothing_ranked_is_an_empty_book():
    assert pr.patient_selection([], ["A"], P) == []


def test_the_book_size_is_l5s():
    ranked = [f"N{i:03d}" for i in range(500)]
    held = ranked[200:260]               # 50 of them rank 201 to 250
    got = pr.patient_selection(ranked, held)
    assert len(got) == 50 == pb.losers_count(500) and got == ranked[200:250]


# ---------------------------------------------------------------------------
# Schedules and books
# ---------------------------------------------------------------------------

def _panel(n=60, days=260, seed=3):
    cal = pd.bdate_range("2018-01-01", periods=days)
    rng = np.random.default_rng(seed)
    names = [f"N{i:02d}" for i in range(n)]
    closes = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.02, (days, n)), axis=0)), index=cal, columns=names)
    universe = {cal[i]: tuple(names[(i // 21) % 5: n - 5 + (i // 21) % 5]) for i in range(20, days, 21)}
    return closes, universe


SMALL = pr.L17Params(min_names=6)


def test_the_control_is_l5s_own_schedule_and_the_first_books_agree():
    closes, universe = _panel()
    sch = pr.l17_schedules(closes, universe, SMALL)
    assert sch["losers"] == pb.l5_schedules(closes, universe, pb.L5Params(min_names=6))["losers"]
    first = min(sch["losers"])
    assert sch["patient_losers"][first] == sch["losers"][first]
    assert set(sch["patient_losers"]) == set(sch["losers"])


def test_every_week_follows_the_rule_by_an_independent_count():
    closes, universe = _panel()
    cal = closes.index
    sch = pr.l17_schedules(closes, universe, SMALL)["patient_losers"]
    held: set = set()
    for fill in sorted(sch):
        signal = cal[cal.get_loc(fill) - 1]
        members = universe[max(d for d in universe if d <= signal)]
        ret = (closes.loc[signal] / closes.iloc[cal.get_loc(signal) - 5] - 1.0)[list(members)].sort_values()
        rank = {s: i + 1 for i, s in enumerate(ret.index)}
        names = set(sch[fill])
        assert len(names) == 6 and names <= set(members)
        keepable = {s for s in held if s in rank and rank[s] <= len(ret) / 2}
        assert keepable <= names or len(keepable) > 6
        bought = names - held
        if bought:                       # no name outside the book is a bigger loser than one bought
            assert max(rank[s] for s in bought) < min(rank[s] for s in rank if s not in names)
        assert not [s for s in names & held if s not in keepable and s not in set(ret.index[:6])]
        held = names


def test_patience_trades_less_and_holds_longer():
    closes, universe = _panel()
    sch = pr.l17_schedules(closes, universe, SMALL)
    turn = {a: pb.name_turnover(sch[a])["mean_name_turnover_per_fill"] for a in pr.ARMS}
    held = {a: pr.holding_time(sch[a])["mean_weeks_held"] for a in pr.ARMS}
    assert turn["patient_losers"] < 0.75 * turn["losers"]
    assert held["patient_losers"] > 1.2 * held["losers"] >= 1.2


def test_holding_time_known_answer():
    d = pd.bdate_range("2020-01-06", periods=3, freq="7D")
    s = {d[0]: {"A": 0.5, "B": 0.5}, d[1]: {"A": 0.5, "C": 0.5}, d[2]: {"A": 0.5, "B": 0.5}}
    assert pr.holding_time(s) == {"fills": 3, "purchases": 4, "mean_weeks_held": 1.5}
    assert pr.holding_time(s, d[1]) == {"fills": 2, "purchases": 3, "mean_weeks_held": pytest.approx(4 / 3)}
    assert pr.holding_time({})["mean_weeks_held"] is None


def _target(closes, universe, signal):
    sch = pr.l17_schedules(closes, universe, SMALL)["patient_losers"]
    return {f: w for f, w in sch.items() if f <= closes.index[closes.index.get_loc(signal) + 1]}


def test_perturbing_everything_after_a_signal_leaves_every_book_up_to_it_identical():
    closes, universe = _panel()
    signal = pb.week_end_signal_days(closes.index)[30]
    later = closes.copy()
    later.loc[later.index > signal] *= np.random.default_rng(9).uniform(0.2, 3.0, later.loc[later.index > signal].shape)
    uni = {d: (m if d <= signal else tuple(reversed(m))[:40]) for d, m in universe.items()}
    assert _target(closes, universe, signal) == _target(later, uni, signal)


def test_mutation_a_leaky_ranking_fails_the_perturbation_check(monkeypatch):
    real = pb.short_term_return
    monkeypatch.setattr(pb, "short_term_return", lambda c, w=5: real(c, w).shift(-1))   # reads tomorrow
    closes, universe = _panel()
    signal = pb.week_end_signal_days(closes.index)[30]
    later = closes.copy()
    later.loc[later.index > signal] *= np.random.default_rng(9).uniform(0.2, 3.0, later.loc[later.index > signal].shape)
    assert _target(closes, universe, signal) != _target(later, universe, signal)


def test_a_gap_in_the_bars_sells_the_name_and_costs_are_charged():
    closes, universe = _panel()
    sch = pr.l17_schedules(closes, universe, SMALL)["patient_losers"]
    fills = sorted(sch)
    week = next(i for i in range(5, len(fills)) if set(sch[fills[i]]) & set(sch[fills[i - 1]]))
    name = sorted(set(sch[fills[week]]) & set(sch[fills[week - 1]]))[0]
    signal = closes.index[closes.index.get_loc(fills[week]) - 1]
    gap = closes.copy()
    gap.loc[signal, name] = np.nan
    assert name not in pr.l17_schedules(gap, universe, SMALL)["patient_losers"][fills[week]]
    built = pr.build_l17_books(closes, universe, TieredCostModel(), params=SMALL)
    assert set(built["books"]) == {"patient_losers", "losers", "equal_weight", "control"}
    first = min(built["schedules"]["losers"])
    assert built["comparison_start"] == closes.index[closes.index.get_loc(first) + 1]
    b = built["books"]
    assert 0 < b["patient_losers"].costs.sum() < b["losers"].costs.sum()


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------

@pytest.fixture()
def small17(monkeypatch):
    monkeypatch.setattr(bt.lab_patient_reversal, "L17Params", lambda: SMALL)
    real = bt.price_universe
    monkeypatch.setattr(bt, "price_universe",
                        lambda data, ex, sha: real(data, ex, sha, rule=bt.UniverseRule(size=20)))


def _json(w3, *extra):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = _run(w3, "l17", "--start", "2005-01-01", *extra)
    return code, json.loads(buf.getvalue()[: buf.getvalue().rindex("}") + 1])


def test_the_coverage_pass_holds_counts_and_no_return(w3, small17, monkeypatch):
    monkeypatch.setattr(bt.lab_patient_reversal, "simulate_book", lambda *a, **k: pytest.fail("a book was simulated"))
    code, rep = _json(w3, "--coverage-only")
    assert code == 0 and rep["study"] == GROUP and rep["coverage_only"] is True
    assert set(rep) == {"study", "wave", "labels", "control_sleeve_id", "primary", "params", "universe",
                        "membership", "coverage_only", "data"}
    m = rep["membership"]
    assert m["patient_losers"]["mean_name_turnover_per_fill"] < m["losers"]["mean_name_turnover_per_fill"]
    text = "\n".join(bt.summary_lines(rep))
    assert "names replaced per fill" in text and "names ranked per signal" in text


def test_the_read_has_every_registered_part_and_freezes(w3, small17, measured):  # noqa: F811
    code, rep = _json(w3, "--freeze")
    path = w3["out"] / "lab_studies" / f"{GROUP}_backtest.json"
    assert path.exists() and code in (0, 2)
    assert rep["labels"] == {"treatment": "patient_losers", "control": "losers"} and rep["wave"] == 4
    assert rep["control_sleeve_id"] == f"{L5}/losers"
    assert rep["primary_read"]["metric"] == "raw_d_t" and rep["primary_read"]["d_t"]["p_better"] is not None
    assert set(rep["gate"]) == {"patient_losers", "losers"}      # neither shared control is gated
    ex = rep["exploratory"]
    assert {"gross_d_t", "turnover", "holding_time_patient_losers", "holding_time_losers",
            "beta_alpha_patient_losers_on_equal_weight", "beta_alpha_losers_on_equal_weight",
            "beta_alpha_patient_losers_on_random", "beta_alpha_losers_on_random", "patient_losers_vs_equal_weight",
            "losers_vs_control",
            "overlap_patient_losers_in_losers", "losers_vs_equal_weight", "patient_losers_vs_control"} <= set(ex)
    assert not [k for k, v in ex.items() if isinstance(v, dict) and "error" in v]
    g = rep["guards"]
    assert g["wave"] == "wave4" and g["m"] == 1 and g["alpha"] == pytest.approx(0.05 / 3) and g["holm_final"] is True
    assert "e_t_vs_equal_weight" in rep["guard_inputs"] and "wave2_lottery" in rep["guard_inputs"]


def test_a_read_without_a_measured_lottery_is_refused(w3, small17, few_draws):  # noqa: F811
    assert _run(w3, "l17", "--start", "2005-01-01", "--freeze") == bt.FREEZE_REFUSED_EXIT
    assert not (w3["out"] / "lab_studies" / f"{GROUP}_backtest.json").exists()


def test_a_frozen_read_must_use_the_registered_start_and_the_gate(w3, small17):
    assert _run(w3, "l17", "--start", "2006-01-01", "--freeze") == 1
    assert _run(w3, "l17", "--no-gate", "--freeze") == 1


# ---------------------------------------------------------------------------
# Guards and scheduler
# ---------------------------------------------------------------------------

def _read(p, alpha=0.05):
    return {"study": GROUP, "primary_read": {"metric": "raw_d_t", "d_t": {"p_better": p}},
            "guard_inputs": {"wave2_lottery": {"status": "measured", "measurable": True, "passes": alpha > 0.03,
                                               "e_t_mean_annualized": alpha, "lottery_p90": 0.03, "n_measured": 200,
                                               "table": {"table_registered": True}}}}


@pytest.mark.parametrize("p, passes", [(0.0166, True), (0.0167, False), (0.03, False)])
def test_l17_is_a_family_of_one_at_a_third_of_the_usual_alpha(tmp_path, p, passes):
    g = lg.guard_report(tmp_path, current=(GROUP, _read(p)))
    row = g["groups"][GROUP]
    assert g["family"] == [GROUP] and g["thresholds"] == pytest.approx([0.05 / 3])
    assert row["holm"]["passes"] is passes and row["both_pass"] is passes and row["holm_label"] == "final"
    text = "\n".join(lg.guard_lines(g))
    assert "alpha = 0.01667" in text and "across the four families" in text and "<= 16.7%" in text


def test_the_other_families_keep_alpha_and_bounds(tmp_path):
    for fam in ("wave1", "wave2", "wave3"):
        g = lg.guard_report(tmp_path, family=fam)
        assert g["alpha"] == 0.05 and g["bounds"] == lg.BOUNDS_LINE and "alpha = 0.05;" in lg.guard_lines(g)[0]


def test_the_scheduler_runs_l17_after_wave_3_on_l5s_bars_and_a_family_of_one_has_no_family_final(tmp_path):
    assert ls.GROUP_ORDER[-5:] == ("l16", "l17", "l18", "l19", "l20") and ls.BARS_FAMILY["l17"] == ls.BARS_FAMILY["l5"] == "from2005"
    assert bt.DEFAULT_STARTS["l17"] == bt.DEFAULT_STARTS["l5"] == "2005-01-01"
    assert ls.carries_own_lottery("l17") and lg.family_of(GROUP) not in lg.STOP_FAMILIES
    path = lg.frozen_path(tmp_path, GROUP)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_read(0.5)))
    s = ls.Scheduler(output_dir=tmp_path, cache_dir=tmp_path / "c", candidates_reader=lambda: [],
                     sleeve_stage=lambda _s: [], now_utc=datetime(2026, 12, 24, 8, tzinfo=timezone.utc))
    s.maybe_family_final("wave4")
    assert not (tmp_path / "lab_studies" / ls.LOG_FILE).exists() and not s.events


# ---------------------------------------------------------------------------
# Eligibility: the control is L5's sleeve
# ---------------------------------------------------------------------------

READ_ON = "2026-12-24T08:00:00+00:00"
JAN = date(2026, 12, 31)                       # the session before the first of January 2027


def _l5(out: Path, trades=True):
    path = le.group_path(out, L5)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"group": L5, "trades": trades, "start": "2026-12-01", "sleeves": {"losers": CONTROL}}))


def _decide(out, pinned=JAN):
    return le.decide_all(out, pinned_end=pinned, now_utc=datetime(2027, 1, 1, 7, 30, tzinfo=timezone.utc),
                         paper_start=date(2026, 12, 1), is_trading_day=weekdays)


def _rec(out):
    return json.loads(le.group_path(out, GROUP).read_text())


def test_l17_trades_when_both_arms_pass_and_l5s_sleeve_trades(tmp_path):
    _l5(tmp_path)
    freeze(tmp_path, GROUP, {"patient_losers": lab_gate(), "losers": lab_gate()}, frozen_on=READ_ON, p=0.9)
    _decide(tmp_path)
    rec = _rec(tmp_path)
    assert rec["trades"] is True and rec["start"] == "2027-01-04"           # p decides nothing here
    st = le.study_by_group(GROUP)
    assert (rec["fidelity_read"], rec["edge_read"]) == (st.fidelity_read, st.edge_read)
    assert rec["primary_control"] == CONTROL and rec["primary_control_check"]["passes"] is True
    trading = le.trading_sleeves(tmp_path)
    assert SLEEVE in trading and trading[CONTROL].group == L5               # L17 never re-owns the control
    assert not (le.eligibility_dir(tmp_path) / le.EQUAL_WEIGHT_FILE).exists()


@pytest.mark.parametrize("gate, l5_trades, why", [
    ({"patient_losers": lab_gate(), "losers": lab_gate(False)}, True, "losers: gate not passed"),
    ({"patient_losers": lab_gate()}, True, "no gate result for 'losers'"),
    ({"patient_losers": lab_gate(False), "losers": lab_gate()}, True, "patient_losers: gate not passed"),
    ({"patient_losers": lab_gate(), "losers": lab_gate()}, False, "does not paper trade"),
])
def test_l17_does_not_trade_when_any_condition_fails(tmp_path, gate, l5_trades, why):
    _l5(tmp_path, l5_trades)
    freeze(tmp_path, GROUP, gate, frozen_on=READ_ON)
    _decide(tmp_path)
    rec = _rec(tmp_path)
    assert rec["trades"] is False and why in rec["reason"]
    assert SLEEVE not in le.trading_sleeves(tmp_path)


def test_an_l5_record_that_trades_without_its_losers_sleeve_is_not_a_control(tmp_path):
    _l5(tmp_path)
    path = le.group_path(tmp_path, L5)
    path.write_text(json.dumps({**json.loads(path.read_text()), "sleeves": {}}))
    freeze(tmp_path, GROUP, {"patient_losers": lab_gate(), "losers": lab_gate()}, frozen_on=READ_ON)
    _decide(tmp_path)
    assert _rec(tmp_path)["trades"] is False


def test_an_undecided_l5_leaves_l17_undecided(tmp_path):
    freeze(tmp_path, GROUP, {"patient_losers": lab_gate(), "losers": lab_gate()}, frozen_on=READ_ON)
    events = _decide(tmp_path)
    assert not le.group_path(tmp_path, GROUP).exists()
    assert [e for e in events if e.kind == "control_undecided" and e.subject == GROUP]


def test_a_decision_delayed_by_l5_starts_at_the_next_session_and_moves_the_reads(tmp_path):
    """L5's record becomes readable only in March: no backdated fills, and both reads move with the start."""
    freeze(tmp_path, GROUP, {"patient_losers": lab_gate(), "losers": lab_gate()}, frozen_on=READ_ON)
    _decide(tmp_path)
    _l5(tmp_path)
    _decide(tmp_path, pinned=date(2027, 3, 12))                             # a Friday
    rec = _rec(tmp_path)
    assert rec["trades"] is True and rec["start"] == "2027-03-15" and rec["start_delayed_from"] == "2027-01-04"
    shift = date(2027, 3, 15) - date(2027, 1, 4)
    assert date.fromisoformat(rec["fidelity_read"]) == date(2027, 4, 1) + shift
    assert date.fromisoformat(rec["edge_read"]) == date(2028, 1, 3) + shift


def test_the_decision_records_l17s_own_guards(tmp_path):
    _l5(tmp_path)
    freeze(tmp_path, GROUP, {"patient_losers": lab_gate(), "losers": lab_gate()}, frozen_on=READ_ON, p=0.01)
    guards = sb._default_guards(tmp_path)
    assert set(guards["groups"]) >= set(le.LIVE_GROUPS)
    le.decide_all(tmp_path, pinned_end=JAN, now_utc=datetime(2027, 1, 1, 7, 30, tzinfo=timezone.utc),
                  paper_start=date(2026, 12, 1), is_trading_day=weekdays, guards=guards)
    info = _rec(tmp_path)["not_a_trading_condition"]
    assert info["available"] is True and info["holm_passes"] is True
    assert info["holm_threshold"] == pytest.approx(0.05 / 3)


def test_l17_waits_for_the_night_before_its_start(tmp_path):
    _l5(tmp_path)
    freeze(tmp_path, GROUP, {"patient_losers": lab_gate(), "losers": lab_gate()}, frozen_on=READ_ON)
    _decide(tmp_path, pinned=date(2026, 12, 30))
    assert not le.group_path(tmp_path, GROUP).exists()


# ---------------------------------------------------------------------------
# Sleeve parity
# ---------------------------------------------------------------------------

def test_the_sleeve_target_is_the_backtests_book_every_week(monkeypatch):
    """Whole schedules, not one fill: the book depends on its past, so a builder that started late
    or on other bars would differ in the early weeks and agree later."""
    from tests.test_lab_sleeve_build import FILL, SIGNAL, make_bars, truncate

    assert sb.ARMS[SLEEVE] == sb.ArmSpec("price", "patient_losers", "weekly") and lab_sleeves.CADENCE[SLEEVE] == "weekly"
    assert sb.FAMILIES["price"][1] == ls.BARS_FAMILY["l17"]
    # The registered 50-name floor would hold all 40 fake names in both arms, so the arms could not differ.
    monkeypatch.setattr(pr.l17_schedules, "__defaults__", (SMALL, 1))
    data = make_bars()
    full = bt.price_universe(data, {"SPY"}, None)
    back = pr.build_l17_books(data["adj_close"].reindex(full["calendar"]), full["universe"], TieredCostModel(),
                              params=SMALL)["schedules"]
    assert back["patient_losers"][FILL] != back["losers"][FILL]
    live = sb.family_schedules("price", truncate(data, SIGNAL), {"SPY"}, None, TieredCostModel(),
                               extra_sessions=[FILL])["schedules"]
    for arm in pr.ARMS:
        want = {f: w for f, w in back[arm].items() if f <= FILL}
        assert len(want) > 100 and live[arm] == want, arm


def test_as_traded_prices_reach_the_cost_model(w3, small17, few_draws):  # noqa: F811
    """A $2 stock and a $200 stock with the same return cost differently to trade."""
    closes, universe = _panel()
    costs = {name: pr.build_l17_books(closes, universe, TieredCostModel(), params=SMALL, trade_prices=prices)
             ["books"]["patient_losers"].costs.sum() for name, prices in (("adj", None), ("raw", closes / 50))}
    assert costs["raw"] != pytest.approx(costs["adj"], rel=0.01)
    seen = []
    real = bt.lab_patient_reversal.build_l17_books
    with pytest.MonkeyPatch.context() as m:
        m.setattr(bt.lab_patient_reversal, "build_l17_books", lambda *a, **k: seen.append(k) or real(*a, **k))
        _json(w3)
    assert seen and seen[0]["trade_prices"] is not None and not seen[0]["trade_prices"].empty


def test_the_random_control_is_a_floor_for_l17_and_l17_gates_neither_shared_control():
    assert GROUP in le.RANDOM_SERVES
    assert GROUP not in le.RANDOM_GATE_READS and GROUP not in le.EQUAL_WEIGHT_GATE_READS


def test_the_registry_entry_is_the_study_files():
    st = le.study_by_group(GROUP)
    assert st.status == lr.STATUS_REGISTERED and st.primary_control == CONTROL and st.start_rule is None
    assert st.sleeve_ids() == (SLEEVE,)
